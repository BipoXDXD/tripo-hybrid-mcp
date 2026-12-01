"""Offline unit tests for base API tools, job store, and JSON-RPC 2.0 stdio protocol."""

from __future__ import annotations

import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tripo_studio_mcp.app import build_application
from tripo_studio_mcp.config import AppConfig
from tripo_studio_mcp.job_store import JobStore
from tripo_studio_mcp.protocol import ERR_INVALID_PARAMS, ERR_METHOD_NOT_FOUND, ERR_PARSE

_PUBLIC_DNS = [(2, 1, 6, "", ("93.184.216.34", 443))]

PAID_TOOL_SAMPLE_ARGS: dict[str, dict] = {
    "tripo_text_to_3d": {"prompt": "a stylized lantern"},
    "tripo_image_to_3d": {"input": {"file_token": "tok-img"}},
    "tripo_multiview_to_3d": {"inputs": [{"file_token": "tok-f"}, {"file_token": "tok-b"}]},
    "tripo_image_to_splat": {"input": {"file_token": "tok-img"}},
    "tripo_generate_image": {"prompt": "front view character turnaround"},
    "tripo_image_to_multiview": {"input": {"file_token": "tok-img"}},
    "tripo_edit_multiview": {
        "input": {"task_id": "mv-1"},
        "prompts": [{"view": "front", "prompt": "add goggles"}],
    },
    "tripo_texture": {"input": {"task_id": "m-1"}},
    "tripo_convert": {"input": {"task_id": "m-1"}, "format": "3MF"},
    "tripo_decimate": {"input": {"task_id": "m-1"}, "face_limit": 5000},
    "tripo_smart_uv": {"input": {"task_id": "m-1"}},
    "tripo_segment": {"input": {"task_id": "m-1"}},
    "tripo_mesh_complete": {"input": {"task_id": "seg-1"}, "completion_mode": "ai_completion"},
    "tripo_smart_segment": {"input": {"file_token": "tok-img"}, "seg_type": "image"},
    "tripo_rig": {"input": {"task_id": "m-1"}},
    "tripo_animate": {"input": {"task_id": "rig-1"}, "animation": "preset:walk"},
}


class _RecordingClient:
    """Offline fake TripoClient that records every network call."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.calls: list[tuple[str, object]] = []
        self.task_responses: list[dict] = []

    def redact(self, text: str) -> str:
        return text.replace("tsk_super_secret_token", "[REDACTED]")

    def get_balance(self) -> dict:
        self.calls.append(("get_balance", None))
        return {"balance": 500, "frozen": 0}

    def get_usage(self) -> dict:
        self.calls.append(("get_usage", None))
        return {"items": []}

    def upload_image(self, file_path: str) -> dict:
        self.calls.append(("upload_image", file_path))
        return {"file_token": "tok-uploaded-img", "upload_method": "multipart"}

    def upload_model(self, file_path: str) -> dict:
        self.calls.append(("upload_model", file_path))
        return {"file_token": "tok-uploaded-model", "upload_method": "multipart"}

    def get_task(self, task_id: str, *, step: bool = False) -> dict:
        self.calls.append(("get_task", (task_id, step)))
        if self.task_responses:
            return self.task_responses.pop(0)
        return {
            "task_id": task_id,
            "status": "success",
            "type": "text_to_model",
            "output": {"pbr_model": "https://cdn.example.com/out/model.glb"},
        }

    def list_tasks(self, task_ids: list[str]) -> dict:
        self.calls.append(("list_tasks", task_ids))
        return {"tasks": [{"task_id": tid, "status": "success"} for tid in task_ids]}

    def post_operation(self, endpoint: str, payload: dict) -> dict:
        self.calls.append(("post_operation", (endpoint, payload)))
        return {"task_id": "task-created-001"}


class TestToolsAndDryRunGuarantees(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.config = AppConfig.from_env(
            {
                "TRIPO_OUTPUT_DIR": str(self.tmp_path / "outputs"),
                "TRIPO_STATE_DIR": str(self.tmp_path / "state"),
            }
        )
        self.client = _RecordingClient(self.config)
        self.store = JobStore(self.config.state_dir)
        self.clock = [0.0]

        def _sleep(sec: float) -> None:
            self.clock[0] += sec

        self.app = build_application(
            config=self.config,
            client=self.client,  # type: ignore[arg-type]
            job_store=self.store,
            sleep_fn=_sleep,
            monotonic_fn=lambda: self.clock[0],
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_exact_hybrid_tools_and_no_api_key_argument(self) -> None:
        tools = self.app.registry.list_tools()
        self.assertEqual(len(tools), 60)
        for tool in tools:
            props = tool["inputSchema"].get("properties", {})
            self.assertNotIn("api_key", props)
            self.assertNotIn("token", props)

    def test_all_16_paid_tools_default_to_dry_run_without_network(self) -> None:
        self.assertEqual(len(PAID_TOOL_SAMPLE_ARGS), 16)
        for name, args in PAID_TOOL_SAMPLE_ARGS.items():
            tool = self.app.registry.get(name)
            assert tool is not None
            result = tool.handler(args)
            self.assertTrue(result["dry_run"], msg=f"{name} must dry-run by default")
            self.assertIn("endpoint", result)
            self.assertIn("payload", result)
            self.assertIn("pricing", result)
            self.assertIn("hint", result)
        self.assertEqual(self.client.calls, [])

    def test_dry_run_with_local_file_does_not_upload_until_approved(self) -> None:
        img = self.tmp_path / "hero.png"
        img.write_bytes(b"\x89PNG\r\n\x1a\nDATA")
        tool = self.app.registry.get("tripo_image_to_3d")
        assert tool is not None

        # Dry-run: zero uploads, zero network calls
        dry = tool.handler({"input": {"file_path": str(img)}})
        self.assertTrue(dry["dry_run"])
        self.assertEqual(dry["pricing"]["estimated_credits"], 30)
        self.assertEqual(self.client.calls, [])

        # Approved: uploads image, submits task, records job history
        live = tool.handler({"input": {"file_path": str(img)}, "approved_spend": True, "max_credits": 30})
        self.assertFalse(live["dry_run"])
        self.assertEqual(live["task_id"], "task-created-001")
        self.assertEqual(self.client.calls[0][0], "upload_image")
        self.assertEqual(self.client.calls[1][0], "post_operation")
        _, submitted_payload = self.client.calls[1][1]  # type: ignore[misc]
        self.assertEqual(submitted_payload["input"], {"file_token": "tok-uploaded-img"})

        # Recorded in recent jobs
        recent = self.app.registry.get("tripo_recent_jobs")
        assert recent is not None
        hist = recent.handler({})
        self.assertEqual(hist["count"], 1)
        self.assertEqual(hist["jobs"][0]["task_id"], "task-created-001")

    def test_plan_status_wait_list_import_rig_check_and_download(self) -> None:
        plan = self.app.registry.get("tripo_plan")
        assert plan is not None
        plan_res = plan.handler({"operation": "text_to_model", "model_version": "v3.1", "quad": True})
        self.assertEqual(plan_res["estimate"]["estimated_credits"], 25)
        self.assertEqual(self.client.calls, [])

        # task_status with step=True
        status_tool = self.app.registry.get("tripo_task_status")
        assert status_tool is not None
        st = status_tool.handler({"task_id": "t-1", "step": True})
        self.assertTrue(st["is_terminal"])
        self.assertEqual(self.client.calls[-1], ("get_task", ("t-1", True)))

        # task_wait polling queued -> running -> success
        self.client.task_responses = [
            {"task_id": "t-wait", "status": "queued"},
            {"task_id": "t-wait", "status": "running"},
            {"task_id": "t-wait", "status": "success", "output": {"model": "https://cdn.example.com/a.glb"}},
        ]
        wait_tool = self.app.registry.get("tripo_task_wait")
        assert wait_tool is not None
        waited = wait_tool.handler({"task_id": "t-wait", "poll_interval_s": 1.0, "timeout_s": 10.0})
        self.assertTrue(waited["is_terminal"])
        self.assertFalse(waited["timed_out"])
        self.assertEqual(waited["polls"], 3)

        # task_wait timeout
        self.client.task_responses = [
            {"task_id": "t-slow", "status": "running"},
            {"task_id": "t-slow", "status": "running"},
        ]
        timed_out = wait_tool.handler({"task_id": "t-slow", "poll_interval_s": 2.0, "timeout_s": 1.0})
        self.assertTrue(timed_out["timed_out"])

        # task_list, import_model, rig_check
        list_tool = self.app.registry.get("tripo_task_list")
        assert list_tool is not None
        self.assertEqual(list_tool.handler({"task_ids": ["a", "b"]})["count"], 2)

        model_file = self.tmp_path / "mesh.glb"
        model_file.write_bytes(b"glTF\x02\x00\x00\x00")
        imp_tool = self.app.registry.get("tripo_import_model")
        assert imp_tool is not None
        imp_res = imp_tool.handler({"input": {"file_path": str(model_file)}})
        self.assertEqual(imp_res["task_id"], "task-created-001")

        rc_tool = self.app.registry.get("tripo_rig_check")
        assert rc_tool is not None
        rc_res = rc_tool.handler({"input": {"task_id": "m-1"}})
        self.assertEqual(rc_res["endpoint"], "/v3/animations/rig-check")

        # download by task_id
        dl_tool = self.app.registry.get("tripo_download")
        assert dl_tool is not None

        def _fake_dl(_url: str, dest: Path, **_kwargs) -> Path:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(b"MODEL_BYTES")
            return dest

        with (
            patch("socket.getaddrinfo", return_value=_PUBLIC_DNS),
            patch("tripo_studio_mcp.tools.download_https_file", side_effect=_fake_dl),
        ):
            dl_res = dl_tool.handler({"task_id": "t-done", "filename": "../../my model"})
        self.assertEqual(len(dl_res["downloaded"]), 1)
        saved_path = Path(dl_res["downloaded"][0]["path"])
        self.assertEqual(saved_path.parent, self.config.output_dir)
        self.assertEqual(saved_path.name, "my_model.glb")


class TestMcpStdioProtocol(unittest.TestCase):
    def test_stdio_lifecycle_and_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg = AppConfig.from_env({"TRIPO_STATE_DIR": tmp})
            client = _RecordingClient(cfg)
            app = build_application(config=cfg, client=client)  # type: ignore[arg-type]

            requests = [
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}}),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}),
                json.dumps({"jsonrpc": "2.0", "id": 3, "method": "tools/list"}),
                json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "tripo_plan", "arguments": {}}}),
                json.dumps({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "no_such_tool", "arguments": {}}}),
                json.dumps({"jsonrpc": "2.0", "id": 6, "method": "unknown/method"}),
                "{not-valid-json",
            ]
            stdin = io.StringIO("\n".join(requests) + "\n")
            stdout = io.StringIO()
            app.server.run_stdio(input_stream=stdin, output_stream=stdout)

            lines = [json.loads(line) for line in stdout.getvalue().strip().splitlines()]
            # 7 responses (notification produces no output)
            self.assertEqual(len(lines), 7)

            init_resp, ping_resp, list_resp, call_resp, bad_tool_resp, bad_method_resp, parse_resp = lines
            self.assertEqual(init_resp["result"]["protocolVersion"], "2025-03-26")
            self.assertEqual(init_resp["result"]["serverInfo"]["name"], "tripo-studio-mcp")
            self.assertEqual(ping_resp["result"], {})
            self.assertEqual(len(list_resp["result"]["tools"]), 60)
            self.assertFalse(call_resp["result"]["isError"])
            self.assertEqual(bad_tool_resp["error"]["code"], ERR_INVALID_PARAMS)
            self.assertEqual(bad_method_resp["error"]["code"], ERR_METHOD_NOT_FOUND)
            self.assertEqual(parse_resp["error"]["code"], ERR_PARSE)


if __name__ == "__main__":
    unittest.main()
