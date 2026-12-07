"""Typed, capability-limited generation changes proposed by a repair model."""

from dataclasses import dataclass, field
from math import isfinite
from types import MappingProxyType


@dataclass(frozen=True)
class ParameterRange:
    minimum: float
    maximum: float
    integer: bool = False

    def accepts(self, value):
        return (type(value) in ((int,) if self.integer else (int, float))
                and self.minimum <= value <= self.maximum and isfinite(value))


@dataclass(frozen=True)
class GenerationTool:
    """Describe the settings an installed, scoped generation backend consumes."""

    render: object
    current: object
    parameters: dict[str, ParameterRange] = field(default_factory=dict)
    prompt_fields: tuple[str, ...] = ()
    controls: tuple[str, ...] = ()
    required_controls: tuple[str, ...] = ()
    prompt_choices: dict[str, tuple[str, ...]] = field(default_factory=dict)
    effect_scope: str = "interval"

    def __post_init__(self):
        if not callable(self.render) or not callable(self.current):
            raise ValueError("generation tool needs a renderer and current-settings resolver")
        if self.effect_scope not in {"interval", "window"}:
            raise ValueError("invalid generation effect scope")
        if not set(self.required_controls) <= set(self.controls):
            raise ValueError("required controls must be supported")
        object.__setattr__(self, "parameters", MappingProxyType(dict(self.parameters)))
        if not set(self.prompt_choices) <= set(self.prompt_fields):
            raise ValueError("invalid bounded prompt fields")
        object.__setattr__(self, "prompt_choices", MappingProxyType(
            {name: tuple(choices) for name, choices in self.prompt_choices.items()}))

    def settings(self, segment, scope):
        return dict(self.current(segment, scope))

    def describe(self, current):
        return {
            "current": current,
            "parameters": {name: {"minimum": rule.minimum, "maximum": rule.maximum,
                                  "integer": rule.integer}
                           for name, rule in self.parameters.items()},
            "prompt_fields": list(self.prompt_fields),
            "prompt_choices": {name: list(choices) for name, choices in self.prompt_choices.items()},
            "control_choices": list(self.controls),
            "required_controls": list(self.required_controls),
        }

    def apply(self, current, changes):
        if not isinstance(changes, dict) or not changes or set(changes) - {
            "parameters", "prompts", "controls"
        }:
            raise ValueError("invalid generation changes")
        params = changes.get("parameters", {})
        prompts = changes.get("prompts", {})
        if not isinstance(params, dict) or not isinstance(prompts, dict):
            raise ValueError("invalid settings")
        if any(name not in self.parameters or not self.parameters[name].accepts(value)
               for name, value in params.items()):
            raise ValueError("unsupported generation parameter")
        if any(name not in self.prompt_fields or not isinstance(value, str) or not value.strip()
               or len(value) > 4000 for name, value in prompts.items()):
            raise ValueError("unsupported generation prompt")
        if any(name in self.prompt_choices and value not in self.prompt_choices[name]
               for name, value in prompts.items()):
            raise ValueError("prompt would exceed the approved staging choices")
        result = dict(current)
        if params:
            result["parameters"] = {**current.get("parameters", {}), **params}
        if prompts:
            result["prompts"] = {**current.get("prompts", {}), **prompts}
        if "controls" in changes:
            controls = changes["controls"]
            if (not isinstance(controls, list) or any(not isinstance(name, str) or name not in self.controls
                                                      for name in controls)
                    or len(set(controls)) != len(controls)
                    or not set(self.required_controls).issubset(controls)):
                raise ValueError("unsupported generation controls")
            result["controls"] = controls
        if result == current:
            raise ValueError("generation settings did not change")
        return result


def new_window_defects(previous, candidate):
    """Compare independently measured obligations, rather than only defect counts."""
    def key(row):
        return row.get("check"), row.get("code"), row.get("identity"), row.get("frame")

    baseline = {key(row) for row in previous}
    return [row for row in candidate if key(row) not in baseline]


def resolve_generation_proposal(tool, current, proposal, previous_settings):
    """Resolve a structured model proposal before an adapter builds its request."""
    if not isinstance(proposal, dict) or set(proposal) != {"tool", "changes"}:
        raise ValueError("missing or unexpected proposal fields")
    settings = tool.apply(current, proposal["changes"])
    if settings in previous_settings:
        raise ValueError("previously executed generation settings")
    return settings
