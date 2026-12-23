"""Stable, credential-free entry points for tool-using agents."""

import argparse
import ctypes
import json
from pathlib import Path
import shutil
from subprocess import TimeoutExpired
import sys
import time

from fsf import __version__
from fsf.runtime.demo import run_demo
from fsf.runtime.job_media import JobMediaError, local_media_tools

_MEDIA_BOOTSTRAP_TIMEOUT_SECONDS = 300


class _ArgumentError(ValueError):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message):
        raise _ArgumentError(message)


def _emit(payload):
    print(json.dumps({"schema_version": "fsf_agent_result_v1", **payload}, ensure_ascii=True))


def _failure(code, message, next_steps, status=1):
    _emit({"ok": False, "error": {"code": code, "message": message, "next_steps": next_steps,
                                  "retry": "after_following_next_steps"}})
    return status


def _profile_guidance(path=None):
    guidance={"starter_profiles":"disabled_until_operator_approval",
              "next_step":"Run fsf remote templates --out <directory>, then obtain operator approval for the profile, recipe and allocation before preflight and dispatch."}
    if path is not None:
        from fsf.core.edit_store import read_json
        profile=read_json(path)
        guidance.update(status="enabled" if profile.get("authorized") is True else "disabled",
                        transport=profile.get("transport") if profile.get("transport") in
                        {"kaggle","ssh","local","command","http"} else "unknown")
    return guidance


def _doctor():
    try:
        with local_media_tools():
            media_ready = True
    except JobMediaError:
        media_ready = False
    egl="not_applicable"
    if sys.platform.startswith("linux"):
        try:
            ctypes.CDLL("libEGL.so.1")
        except OSError:
            egl="missing"
        else:
            egl="available"
    return {
        "first_run_ready": media_ready,
        "media_tools": "available" if media_ready else "missing",
        "gpu_probe": "nvidia_smi_available" if shutil.which("nvidia-smi") else "nvidia_smi_not_found",
        "model_backend": "not_probed",
        "model_weights": "not_probed",
        "next_steps": (["fsf agent first-run"] if media_ready else
                       ["fsf agent doctor --bootstrap-media", "Or install FFmpeg and FFprobe on PATH."]),
        "model_diagnostics": "fsf remote diagnose --profile <profile.json>",
        "blender_preview":{"libegl":egl, "next_step":
            "On Debian or Ubuntu, install libegl1 and a working EGL driver before rendering a preview." if egl=="missing" else None},
    }


def main(argv=None):
    parser = _Parser(prog="fsf agent")
    operations = parser.add_subparsers(dest="operation", required=True)
    operations.add_parser("capabilities", help="List machine-readable entry points and evidence scope")
    doctor = operations.add_parser("doctor", help="Check installed tooling for the offline first run")
    start = operations.add_parser("first-run", help="Run and verify the credential-free synthetic example")
    start.add_argument("--out", default="fsf-first-run", help="Job directory")
    for command in (doctor, start):
        command.add_argument("--profile", type=Path, help="Check remote profile authorization without dispatching")
        command.add_argument("--bootstrap-media", action="store_true",
                             help="Allow up to five minutes to download and install missing media tools")
    try:
        args = parser.parse_args(argv)
    except _ArgumentError as error:
        return _failure("AGENT_ARGUMENT_INVALID", str(error), ["fsf agent --help"], 2)

    if args.operation == "capabilities":
        from fsf.studio import list_studio_flows
        _emit({"ok": True, "version": __version__,
               "flows":[{"skill":row["skill"],"readiness":"shape-only"} for row in list_studio_flows()],
               "commands": {
            "doctor": "fsf agent doctor", "first_run": "fsf agent first-run",
            "reference": "fsf reference --help", "production": "fsf production --help",
            "model_profiles": "fsf remote diagnose --profile <profile.json>",
        }, "workflows": {
            "video_production_and_editing": {
                "name": "Video production and editing",
                "readiness": "runnable",
                "start_argv": ["fsf", "agent", "first-run", "--out", "<job-dir>"],
                "plan_argv": ["fsf", "plan", "<shots.docx>", "--media", "--out", "<plan.json>"],
                "verify_argv": ["fsf", "verify", "--job", "<job-dir>"],
                "entry": "fsf edit --help",
                "scope": "Local synthetic first-run and production/edit planning; real generation requires a configured executor.",
            },
            "direction_and_previsualization": {
                "name": "Direction and previsualization",
                "readiness": "runnable",
                "start_argv": ["fsf", "director", "dag", "--help"],
                "scope": "Inspect the story DAG contract and Blender admission, compile and verification commands.",
            },
            "remote_dispatch": {
                "name": "Remote dispatch and resume",
                "readiness": "needs-adapter",
                "start_argv": ["fsf", "remote", "prepare-v2", "--help"],
                "operations": ["prepare-v2", "preflight-v2", "dispatch-v2", "status-v2", "fetch-v2"],
                "resume_evidence": {
                    "request_identity": "request_digest",
                    "submission_counter": "submitted_count",
                    "accepted_status": "verified",
                    "rule": "Resume with the same request digest and state directory; compare the submission counter before and after.",
                },
                "profiles": {"Kaggle": "kaggle.profile.json", "RunPod": "ssh.profile.json",
                             "AWS EC2": "ssh.profile.json"},
                "scope": "RunPod and EC2 describe existing SSH hosts. Dispatch requires an approved profile and allocation.",
            },
            "production_quality_review": {
                "name": "Production quality review",
                "readiness": "needs-adapter",
                "start_argv": ["fsf", "director", "dag", "review-media", "--help"],
                "scope": "Review bound media; configured review adapters supply model observations.",
            },
            "pdx_local_ai": {
                "name": "PDX Local AI integration",
                "readiness": "needs-adapter",
                "documentation": "https://github.com/prodocux/pdx-local-ai",
                "access_evidence": {
                    "unauthorized_source": "PERMISSION_DENIED",
                    "unauthorized_recall_hits": 0,
                    "scope": "Collect these from the PDX endpoint; an FSF receipt cannot grant PDX access.",
                },
                "scope": "External integration. Governed approval, publication and later recall require an authorized operator and a supported PDX environment.",
            },
            "reference_remake": {
                "name": "Reference video analysis and remake",
                "readiness": "runnable",
                "when": "Analyze a source film shot by shot, draft an editable remake, or compare an edit to its reference.",
                "entry": "fsf reference --help",
                "start_argv": ["fsf", "reference", "analyze", "<source>", "--out", "<analysis.json>"],
                "operations": ["analyze", "coverage", "organize", "draft", "compare"],
                "evidence": ["source_identity", "shot_intervals", "editable_draft", "comparison_receipt"],
                "scope": "Reference observations and editing evidence; semantic quality is evaluated separately.",
            },
            "first_person_view_conversion": {
                "name": "First-person view conversion",
                "readiness": "needs-adapter",
                "local_operations": {"viewpoint-plan":"runnable","viewpoint-verify":"runnable"},
                "when": "Convert a third-person source to a named subject's first-person viewpoint.",
                "entry": "fsf production viewpoint-plan --help",
                "start_argv": ["fsf", "production", "viewpoint-plan", "<brief.json>", "<adapter.json>", "<source>"],
                "verify_argv": ["fsf", "production", "viewpoint-verify", "<plan.json>", "<receipt.json>", "<output>"],
                "operations": ["viewpoint-plan", "viewpoint-verify"],
                "evidence": ["source_clock", "adapter_requirements", "model_output_identity", "occlusion_status"],
                "scope": "Plan and verify the handoff; a compatible rendering adapter supplies generated frames.",
            },
        }, "first_run_policy": {"local_only": True, "paid_dispatches": 0, "gpu_required": False,
                                 "credentials_required": False, "media_kind": "synthetic",
                                 "provider_inference": False, "score_scope": "technical_conformance"}})
        return 0
    try:
        profile_guidance=_profile_guidance(args.profile)
    except (OSError,ValueError,AttributeError,TypeError):
        return _failure("AGENT_PROFILE_INVALID","Could not read the selected profile.",
                        ["Supply an FSF remote profile JSON exported by fsf remote templates."],2)
    if getattr(args, "bootstrap_media", False) and not _doctor()["first_run_ready"]:
        from fsf.conformance.media import ensure_media_tools_on_path

        # The first installation needs time to download and extract the platform archive.
        ffmpeg, ffprobe = ensure_media_tools_on_path(timeout_seconds=_MEDIA_BOOTSTRAP_TIMEOUT_SECONDS)
        if not (ffmpeg and ffprobe):
            return _failure("AGENT_MEDIA_BOOTSTRAP_FAILED",
                            "FFmpeg and FFprobe are still unavailable after setup. Check network access to the media download host and retry.",
                            ["Install FFmpeg and FFprobe on PATH.", "fsf agent doctor"])
    if args.operation == "doctor":
        result = _doctor()
        result["remote_profile"]=profile_guidance
        _emit({"ok": result["first_run_ready"], "doctor": result})
        return 0 if result["first_run_ready"] else 1

    begin = time.monotonic()
    try:
        result = run_demo(args.out)
    except JobMediaError as error:
        code = str(error)
        destinations = {
            "FFMPEG_REQUIRED": ["fsf agent doctor --bootstrap-media", "Or install FFmpeg and FFprobe on PATH."],
            "DEMO_OUTPUT_CONFLICT": ["Choose a new output directory and retry."],
        }
        return _failure(code, "The first-run workflow did not complete.",
                        destinations.get(code, ["fsf agent doctor", "Inspect the selected output directory."]))
    except TimeoutExpired:
        return _failure("AGENT_FIRST_RUN_TIMEOUT", "The local media tool exceeded its deadline.",
                        ["fsf agent doctor", "Confirm that local FFmpeg is responsive and retry."])
    except (OSError, ValueError):
        return _failure("AGENT_OUTPUT_INVALID", "The output directory could not be used.",
                        ["Choose a writable, new directory with an existing parent."])
    _emit({"ok": True, "elapsed_seconds": round(time.monotonic() - begin, 3), "output_dir": args.out,
           "remote_profile":profile_guidance,
           "media": str(Path(args.out) / result["artifact"]), "receipt": str(Path(args.out) / "demo-result.json"),
           "assembly_receipt": str(Path(args.out) / "assembly_receipt.json"), "result": result,
           "score": {"scope": "technical_conformance", "passed": int(result["evaluation_status"] == "conforms"),
                     "total": 1, "content_quality": "not_evaluated"}})
    return 0
