"""Model adapter for the FSF scoped video repair JSON protocol."""

import json
import os
import sys
from urllib.error import URLError
from urllib.request import Request, urlopen


ROUTES = (
    ("NEBIUS_API_KEY", "https://api.tokenfactory.nebius.com/v1/chat/completions",
     "nvidia/Nemotron-3.5-Super-VL"),
    ("NVIDIA_API_KEY", "https://integrate.api.nvidia.com/v1/chat/completions",
     "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning"),
)


def propose(job):
    allowed = job["allowed_tools"]
    if not allowed or any(not isinstance(tool, str) or not tool for tool in allowed):
        raise ValueError("invalid tool list")
    evidence = {key: value for key, value in job.items() if key != "previews"}
    content = [{
        "type": "text",
        "text": (
            "Select a repair tool for this film window. You are proposing a repair, "
            "not verifying the resulting film. Use the observed defect and avoid "
            "repeating a tool that failed on the same range if another tool fits. "
            'For a generation tool, return {"tool":"allowed_name","changes":{...}}. '
            "Use only advertised parameter names and bounds, prompt fields, and control choices. "
            "Make a concrete change to the active settings that addresses the measurement. "
            'For a fixed tool, return only {"tool":"allowed_name"}. '
            + json.dumps(evidence)
        ),
    }]
    previews = job.get("previews", [])
    if previews:
        indices = {0, len(previews) // 2, len(previews) - 1}
        for index in sorted(indices):
            record = previews[index]
            content.extend([
                {"type": "text", "text": f"Candidate frame {record['frame']}"},
                {"type": "image_url", "image_url": {
                    "url": "data:image/jpeg;base64," + record["jpeg_base64"]}},
            ])
    planner_model = os.environ.get("FSF_NEBIUS_PLANNER_MODEL")
    routes = [(ROUTES[0][0], ROUTES[0][1], planner_model)] if planner_model else ROUTES
    for key_name, endpoint, model in routes:
        key = os.environ.get(key_name)
        if not key:
            continue
        model_content = content[0]["text"] if os.environ.get("FSF_PLANNER_TEXT_ONLY") == "1" else content
        payload = {"model": model, "messages": [{"role": "user", "content": model_content}],
                   "max_tokens": 512, "temperature": 0.1}
        if key_name == "NVIDIA_API_KEY":
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        request = Request(endpoint, json.dumps(payload).encode("utf-8"), headers={
            "Authorization": f"Bearer {key}", "Content-Type": "application/json",
        })
        try:
            with urlopen(request, timeout=25) as response:
                result = json.loads(response.read(131072))
            decision = json.loads(result["choices"][0]["message"]["content"])
            if (isinstance(decision, dict) and set(decision) in ({"tool"}, {"tool", "changes"})
                    and isinstance(decision["tool"], str) and decision["tool"] in allowed):
                return decision
        except (URLError, TimeoutError, ValueError, KeyError, IndexError, TypeError):
            continue
    return None


if __name__ == "__main__":
    print(json.dumps(propose(json.load(sys.stdin))))
