import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock
import json

from werkzeug.exceptions import BadGateway

from app.ai_client import FIELDS

from app import create_app
from app.ai_client import build_context


class AppTest(unittest.TestCase):
    def setUp(self):
        # Never read the developer's real .env while testing.
        self.dotenv = patch("app.load_dotenv").start()
        self.addCleanup(patch.stopall)
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "games.db"
        self.app = create_app(self.path)
        self.client = self.app.test_client()

    def tearDown(self):
        self.directory.cleanup()

    def test_loads_root_dotenv_without_overriding_environment(self):
        self.dotenv.assert_called_once_with(
            Path(__file__).resolve().parents[2] / ".env", override=False
        )

    def create_game(self):
        response = self.client.post("/api/games", json={
            "title": "Test game", "rules": "Take turns.", "players": ["Ada", "Lin"],
        })
        self.assertEqual(response.status_code, 201)
        return response.json

    def test_persistent_rules_and_ordered_moves(self):
        game = self.create_game()
        for player, action in [("Ada", "Go north"), ("Lin", "Open door")]:
            response = self.client.post(f"/api/games/{game['id']}/moves", json={
                "player": player, "action": action,
            })
            self.assertEqual(response.status_code, 201)
        restarted = create_app(self.path).test_client()
        saved = restarted.get(f"/api/games/{game['id']}").json
        self.assertEqual(saved["rules"], "Take turns.")
        self.assertEqual([m["turn_number"] for m in saved["moves"]], [1, 2])
        self.assertEqual([m["action"] for m in saved["moves"]], ["Go north", "Open door"])
        self.assertEqual(len(build_context(saved)["moves"]), 2)
        self.assertEqual(len(restarted.get("/api/games").json["games"]), 1)

    def test_invalid_moves_do_not_change_history(self):
        game = self.create_game()
        url = f"/api/games/{game['id']}/moves"
        for payload in [{"player": "Unknown", "action": "Move"}, {"player": "Ada", "action": " "}]:
            self.assertEqual(self.client.post(url, json=payload).status_code, 400)
        self.assertEqual(self.client.get(f"/api/games/{game['id']}").json["moves"], [])
        valid = self.client.post(url, json={"player": "Ada", "action": "Move"})
        self.assertEqual(valid.json["moves"][0]["turn_number"], 1)

    def test_journal_persists_and_stays_with_its_session(self):
        first = f"/api/games/{self.create_game()['id']}"
        second = f"/api/games/{self.create_game()['id']}"
        self.assertEqual(self.client.get(first).json["notes"], [])
        for invalid in [" ", "x" * 501]:
            self.assertEqual(self.client.post(first + "/notes", json={"text": invalid}).status_code, 400)
        self.assertEqual(self.client.post("/api/games/999/notes", json={"text": "Clue"}).status_code, 404)

        created = self.client.post(first + "/notes", json={"text": "  A key under the rug.  "})
        self.assertEqual(created.status_code, 201)
        note, = created.json["notes"]
        self.assertEqual(note["text"], "A key under the rug.")
        newer = self.client.post(first + "/notes", json={"text": "The back door was unlocked."})
        self.assertEqual(newer.json["notes"][1], note)

        restarted = create_app(self.path).test_client()
        self.assertEqual(restarted.get(first).json["notes"], newer.json["notes"])
        self.assertEqual(restarted.get(second).json["notes"], [])
        self.assertEqual(restarted.delete(f"{second}/notes/{note['id']}").status_code, 404)
        removed = restarted.delete(f"{first}/notes/{note['id']}")
        self.assertEqual(removed.json["notes"], newer.json["notes"][:1])
        self.assertEqual(restarted.delete(first).status_code, 200)
        with sqlite3.connect(self.path) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM game_notes").fetchone()[0], 0)

    def test_existing_database_gets_a_journal_without_losing_moves(self):
        url = f"/api/games/{self.create_game()['id']}"
        self.client.post(url + "/moves", json={"player": "Ada", "action": "Open the door"})
        # Simulate a database from before the journal table existed.
        with sqlite3.connect(self.path) as connection:
            connection.execute("DROP TABLE game_notes")
        upgraded = create_app(self.path).test_client()
        game = upgraded.get(url).json
        self.assertEqual(game["moves"][0]["action"], "Open the door")
        self.assertEqual(game["notes"], [])
        self.assertEqual(upgraded.post(url + "/notes", json={"text": "A broken lock"}).status_code, 201)

    @patch.dict("os.environ", {"OPENAI_API_KEY": "test-key"})
    @patch("app.ai_client.track_game_status")
    def test_status_starts_cached_updates_after_moves_and_survives_failure(self, track):
        game = self.create_game()
        url = f"/api/games/{game['id']}"
        starting = [{"label": "Turns left", "value": "5"}]
        track.return_value = starting
        result = self.client.post(url + "/status")
        self.assertEqual(result.json, {"items": starting, "through_turn": 0, "current": True})
        self.assertEqual(track.call_args.args[0]["new_moves"], [])
        self.client.post(url + "/notes", json={"text": "Private player notes"})
        restarted = create_app(self.path).test_client()
        self.assertEqual(restarted.post(url + "/status").json, result.json)
        self.assertEqual(track.call_count, 1)

        move = {"player": "Ada", "action": "Open the door"}
        restarted.post(url + "/moves", json=move)
        track.side_effect = BadGateway()
        self.assertEqual(restarted.post(url + "/status").json,
                         {"items": starting, "through_turn": 0, "current": False})
        context = track.call_args.args[0]
        self.assertNotIn("notes", context)
        self.assertEqual(context["previous_status"], starting)
        self.assertEqual(context["previous_turn"], 0)
        self.assertEqual([move["action"] for move in context["new_moves"]], ["Open the door"])

        track.side_effect = None
        track.return_value = [{"label": "Turns left", "value": "4"}]
        self.assertEqual(restarted.post(url + "/status").json,
                         {"items": track.return_value, "through_turn": 1, "current": True})
        self.assertEqual(restarted.delete(url).status_code, 200)
        with sqlite3.connect(self.path) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM game_status").fetchone()[0], 0)

    @patch.dict("os.environ", {"OPENAI_API_KEY": "test-key"})
    @patch("app.ai_client.urlopen")
    def test_status_provider_accepts_empty_and_rejects_unsupported_quotes(self, urlopen):
        rules = "The investigation lasts five turns."
        game = self.client.post("/api/games", json={"title": "Mystery", "rules": rules, "players": ["Ada"]}).json
        url = f"/api/games/{game['id']}"
        response = MagicMock()
        urlopen.return_value.__enter__.return_value = response

        def provider_returns(items):
            response.read.return_value = json.dumps({"choices": [{"finish_reason": "stop", "message": {
                "content": json.dumps({"items": items}),
            }}]})

        provider_returns([{"label": "Health", "value": "100", "rule": "Start with 100 health."}])
        self.assertEqual(self.client.post(url + "/status").status_code, 502)
        provider_returns([{"label": "Turns left", "value": "5", "rule": rules}])
        self.assertEqual(self.client.post(url + "/status").json["items"], [{"label": "Turns left", "value": "5"}])

        self.client.put(url, json={"title": game["title"], "rules": "Take turns.", "players": ["Ada"]})
        provider_returns([])
        self.assertEqual(self.client.post(url + "/status").json,
                         {"items": [], "through_turn": 0, "current": True})

    @patch.dict("os.environ", {"OPENAI_API_KEY": "test-key"})
    @patch("app.ai_client.track_game_status")
    def test_status_does_not_save_report_after_game_advances(self, track):
        url = f"/api/games/{self.create_game()['id']}"

        def make_move(_context):
            separate_app = create_app(self.path).test_client()
            self.assertEqual(separate_app.post(url + "/moves", json={"player": "Ada", "action": "Move"}).status_code, 201)
            return [{"label": "Turns left", "value": "2"}]

        track.side_effect = make_move
        self.assertEqual(self.client.post(url + "/status").status_code, 409)
        with sqlite3.connect(self.path) as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM game_status").fetchone()[0], 0)

    def test_validation_and_missing_game(self):
        for payload in [[], {}, {"title": "X", "rules": "Y", "players": ["Ada", " Ada "]}]:
            self.assertEqual(self.client.post("/api/games", json=payload).status_code, 400)
        self.assertEqual(self.client.get("/api/games/999").status_code, 404)
        self.assertEqual(self.client.post("/api/games/999/moves", json={"player": "Ada", "action": "Move"}).status_code, 404)

    def idea(self):
        return {field: f"Example {field}" for field in FIELDS}

    @patch("app.ai_client.generate_idea")
    def test_generation_revision_and_approval(self, generate):
        generate.return_value = self.idea()
        response = self.client.post("/api/ideas/draft", json={"prompt": "A space mystery", "genre": "Mystery"})
        self.assertEqual(response.status_code, 200)
        original = response.json["idea"]
        self.assertEqual(self.client.get("/api/ideas").json["ideas"], [])
        revised = {**original, "objective": "Cooperate to escape"}
        generate.return_value = revised
        response = self.client.post("/api/ideas/draft", json={"prompt": "Make it cooperative", "idea": original})
        self.assertEqual(response.json["idea"], revised)
        self.assertEqual(generate.call_args.args[0]["current_idea"], original)
        self.assertEqual(generate.call_args.args[0]["request"], "Make it cooperative")
        saved = self.client.post("/api/ideas", json={"idea": revised})
        self.assertEqual(saved.status_code, 201)
        restarted = create_app(self.path).test_client()
        self.assertEqual(restarted.get("/api/ideas").json["ideas"][0]["idea"], revised)

    def test_independent_instances_and_invalid_players(self):
        saved = self.client.post("/api/ideas", json={"idea": self.idea()}).json
        url = f"/api/ideas/{saved['id']}/instances"
        self.assertEqual(self.client.post(url, json={"players": ["Ada", "Ada"]}).status_code, 400)
        self.assertEqual(self.client.get("/api/games").json["games"], [])
        first = self.client.post(url, json={"players": ["Ada"]}).json
        second = self.client.post(url, json={"players": ["Lin"]}).json
        self.assertNotEqual(first["id"], second["id"])
        self.client.post(f"/api/games/{first['id']}/moves", json={"player": "Ada", "action": "Explore"})
        self.assertEqual(self.client.get(f"/api/games/{second['id']}").json["moves"], [])
        self.assertIn(self.idea()["setup"], first["rules"])
        self.assertEqual(self.client.post("/api/ideas/999/instances", json={"players": ["Ada"]}).status_code, 404)

    def test_idea_validation_and_missing_configuration(self):
        for payload in [{}, {"prompt": " "}, {"prompt": "x", "idea": []}]:
            self.assertEqual(self.client.post("/api/ideas/draft", json=payload).status_code, 400)
        self.assertEqual(self.client.post("/api/ideas", json={"idea": {}}).status_code, 400)
        with patch.dict("os.environ", {"OPENAI_API_KEY": ""}):
            self.assertEqual(self.client.post("/api/ideas/draft", json={"prompt": "Adventure"}).status_code, 503)

    @patch.dict("os.environ", {"OPENAI_API_KEY": "test-key"})
    @patch("app.ai_client.urlopen")
    def test_ai_adapter_validates_provider_output(self, urlopen):
        response = MagicMock()
        response.read.return_value = json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(self.idea())}}]})
        urlopen.return_value.__enter__.return_value = response
        self.assertEqual(self.client.post("/api/ideas/draft", json={"prompt": "Adventure"}).status_code, 200)
        response.read.return_value = json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": "{}"}}]})
        self.assertEqual(self.client.post("/api/ideas/draft", json={"prompt": "Adventure"}).status_code, 502)
        urlopen.side_effect = TimeoutError()
        self.assertEqual(self.client.post("/api/ideas/draft", json={"prompt": "Adventure"}).status_code, 502)

    def test_edit_idea_preserves_sessions_and_delete_keeps_them(self):
        saved = self.client.post("/api/ideas", json={"idea": self.idea()}).json
        url = f"/api/ideas/{saved['id']}"
        original = self.client.post(url + "/instances", json={"players": ["Ada"]}).json
        updated = {**self.idea(), "title": "Revised title", "rules": "New rules"}
        self.assertEqual(self.client.put(url, json={"idea": updated}).status_code, 200)
        self.assertEqual(self.client.get(f"/api/games/{original['id']}").json["rules"], original["rules"])
        new = self.client.post(url + "/instances", json={"players": ["Lin"]}).json
        self.assertEqual(new["title"], "Revised title")
        self.assertIn("New rules", new["rules"])
        self.assertEqual(self.client.delete(url).status_code, 200)
        self.assertEqual(self.client.get("/api/ideas").json["ideas"], [])
        self.assertEqual(self.client.get(f"/api/games/{original['id']}").status_code, 200)
        self.assertEqual(self.client.delete(url).status_code, 404)

    def test_edit_and_delete_session_preserves_history_and_idea(self):
        saved = self.client.post("/api/ideas", json={"idea": self.idea()}).json
        game = self.client.post(f"/api/ideas/{saved['id']}/instances", json={"players": ["Ada", "Lin"]}).json
        url = f"/api/games/{game['id']}"
        self.client.post(url + "/moves", json={"player": "Ada", "action": "Explore"})
        changes = {"title": "Renamed session", "rules": "Updated rules", "players": ["Ada", "Sam"]}
        response = self.client.put(url, json=changes)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["title"], changes["title"])
        self.assertEqual(response.json["moves"][0]["action"], "Explore")
        for players in [["Sam"], ["Ada", "Ada"], []]:
            self.assertEqual(self.client.put(url, json={**changes, "players": players}).status_code, 400)
        self.assertEqual(self.client.get(url).json["players"], ["Ada", "Sam"])
        self.assertEqual(self.client.delete(url).status_code, 200)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(len(self.client.get("/api/ideas").json["ideas"]), 1)
        self.assertEqual(self.client.delete(url).status_code, 404)

    def test_management_validation_and_missing_records(self):
        self.assertEqual(self.client.put("/api/ideas/999", json={"idea": self.idea()}).status_code, 404)
        self.assertEqual(self.client.put("/api/ideas/999", json={"idea": {}}).status_code, 400)
        self.assertEqual(self.client.put("/api/games/999", json={"title": "X", "rules": "Y", "players": ["Ada"]}).status_code, 404)

    @patch.dict("os.environ", {"OPENAI_API_KEY": "test-key", "OPENAI_REASONING_EFFORT": "high"})
    @patch("app.ai_client.urlopen")
    def test_reasoning_effort_configuration(self, urlopen):
        response = MagicMock()
        response.read.return_value = json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(self.idea())}}]})
        urlopen.return_value.__enter__.return_value = response
        for effort in ["high", ""]:
            with patch.dict("os.environ", {"OPENAI_REASONING_EFFORT": effort}):
                self.assertEqual(self.client.post("/api/ideas/draft", json={"prompt": "Adventure"}).status_code, 200)
                payload = json.loads(urlopen.call_args.args[0].data)
                if effort:
                    self.assertEqual(payload["reasoning_effort"], effort)
                else:
                    self.assertNotIn("reasoning_effort", payload)
        urlopen.reset_mock()
        with patch.dict("os.environ", {"OPENAI_REASONING_EFFORT": "invalid"}):
            self.assertEqual(self.client.post("/api/ideas/draft", json={"prompt": "Adventure"}).status_code, 503)
            urlopen.assert_not_called()

    def test_frontend_and_health(self):
        for path in ["/", "/static/app.js", "/static/styles.css", "/api/health"]:
            response = self.client.get(path)
            self.assertEqual(response.status_code, 200)
            response.close()


if __name__ == "__main__":
    unittest.main()
