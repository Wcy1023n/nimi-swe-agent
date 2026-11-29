import json
import threading
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from minisweagent.config import get_config_from_spec
from minisweagent.run.benchmarks.swebench import RunBatchProgressManager, process_instance
from minisweagent.utils.serialize import recursive_merge


def test_agentdiet_projects_only_later_requests_and_keeps_raw_trajectory(tmp_path: Path, reset_global_stats):
    requests: list[dict] = []
    main_model, reflector = "gpt-6.1-sol", "gpt-6.1-terra"
    commands = [
        "echo " + "raw-word " * 620,
        "echo second",
        "echo third",
        "echo COMPLETE_TASK_AND_SUBMIT_FINAL_OUTPUT&&echo sample-patch",
    ]

    class ResponsesHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(request)
            step = sum(row["model"] == main_model for row in requests)
            reasoning = {"type": "reasoning", "id": f"rs_{step}", "summary": [], "encrypted_content": "opaque"}
            if request["model"] == reflector:
                start = request["input"].index("<step ")
                stop = request["input"].index("</step>\n\nNow") + len("</step>")
                window = ET.fromstring("<window>" + request["input"][start:stop] + "</window>")
                target = window.find("step[@id='1']")
                target.find("result").text = "compressed-output"
                output = {
                    "type": "message",
                    "id": "msg_reflection",
                    "status": "completed",
                    "role": "assistant",
                    "content": [
                        {"type": "output_text", "text": ET.tostring(target, encoding="unicode"), "annotations": []}
                    ],
                }
            else:
                output = {
                    "type": "function_call",
                    "id": f"fc_{step}",
                    "call_id": f"call_{step}",
                    "name": "bash",
                    "arguments": json.dumps({"command": commands[step - 1]}),
                    "status": "completed",
                }
            response = json.dumps(
                {
                    "id": f"resp_{step}",
                    "object": "response",
                    "created_at": 1,
                    "model": request["model"],
                    "status": "completed",
                    "output": [reasoning, output],
                    "usage": {
                        "input_tokens": 100,
                        "output_tokens": 10,
                        "total_tokens": 110,
                        "input_tokens_details": {"cached_tokens": 20, "cache_write_tokens": 30},
                        "output_tokens_details": {"reasoning_tokens": 2},
                    },
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

    instance = {"instance_id": "agentdiet-fixture", "problem_statement": "Replay a short SWE-bench interaction."}
    with ThreadingHTTPServer(("127.0.0.1", 0), ResponsesHandler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        settings = {
            "environment": {"environment_class": "local", "cwd": str(tmp_path), "env": {"BASH_ENV": ""}},
            "model": {
                "model_name": f"openai/{main_model}",
                "cost_tracking": "ignore_errors",
                "model_kwargs": {"api_base": f"http://127.0.0.1:{server.server_port}/v1", "api_key": "local-fixture"},
            },
            "agent": {"step_limit": 4},
            "agentdiet": {"usd_per_million": {"uncached": 2, "cache_read": 1, "cache_write": 0.5, "output": 3}},
        }
        config = recursive_merge(
            get_config_from_spec("swebench.yaml"), get_config_from_spec("agentdiet.yaml"), settings
        )

        def run(name: str, enabled: bool):
            requests.clear()
            output_dir = tmp_path / name
            output_dir.mkdir()
            process_instance(
                instance,
                output_dir,
                recursive_merge(config, {"agentdiet": {"enabled": enabled}}),
                RunBatchProgressManager(1),
            )
            instance_dir = output_dir / instance["instance_id"]
            traj = instance_dir / f"{instance['instance_id']}.traj.json"
            return json.loads(traj.read_text()), requests.copy(), instance_dir

        try:
            baseline, baseline_requests, _ = run("baseline", False)
            enabled, enabled_requests, instance_dir = run("enabled", True)
        finally:
            server.shutdown()
            thread.join()

    assert baseline["info"]["exit_status"] == enabled["info"]["exit_status"] == "Submitted"
    assert baseline["info"]["submission"] == enabled["info"]["submission"] == "sample-patch\n"
    assert "agentdiet" not in baseline["info"]
    assert len(baseline_requests) == 4
    assert [row["model"] for row in enabled_requests] == [main_model, main_model, main_model, reflector, main_model]
    assert enabled_requests[:3] == baseline_requests[:3]
    reflection = enabled_requests[3]
    assert reflection["store"] is False and reflection["reasoning"]["effort"] == "high"
    assert reflection["input"].endswith("Now, compress the step 1.")

    def first_output(messages):
        return next(message for message in messages if message.get("type") == "function_call_output")

    raw = first_output(enabled["messages"])
    assert raw["output"] == first_output(baseline_requests[-1]["input"])["output"]
    assert raw["extra"]["raw_output"].count("raw-word") == 620
    projected = first_output(enabled_requests[-1]["input"])
    assert projected["call_id"] == raw["call_id"] and "compressed-output" in projected["output"]
    assert [item for item in enabled_requests[-1]["input"] if item.get("type") == "reasoning"] == [
        item for item in baseline_requests[-1]["input"] if item.get("type") == "reasoning"
    ]
    summary = enabled["info"]["agentdiet"]
    assert (summary["reflection_calls"], summary["replaced_step_ids"]) == (1, [1])
    events = [
        json.loads(line) for line in (instance_dir / summary["trace_path"]).read_text(encoding="utf-8").splitlines()
    ]
    call = next(event for event in events if event["event"] == "reflection_call")
    assert call["normalized_usage"]["cache_write_tokens"] == 30
    assert summary["reflection_cost_usd"] == call["cost_usd"] == 165 / 1_000_000
