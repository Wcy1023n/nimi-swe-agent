"""Map a complete mini-SWE Responses interaction to the AgentDiet artifact's step XML."""

import copy
import json
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, replace
from xml.sax.saxutils import escape, quoteattr

_RETURN_CODE = r"<returncode>([0-9]+)</returncode>\s*"
_OUTPUT = re.compile(rf"\A({_RETURN_CODE}<output>\n?)(.*?)(\n?</output>\s*)\Z", re.S)
_TRUNCATED = re.compile(
    rf"\A({_RETURN_CODE}<warning>.*?</warning>\s*<output_head>\n?)(.*?)"
    r"(\n?</output_head>\s*<elided_chars>([0-9]+) characters elided</elided_chars>\s*<output_tail>\n?)(.*?)"
    r"(\n?</output_tail>\s*)\Z",
    re.S,
)
_INVALID_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


@dataclass(frozen=True)
class ObservationLayout:
    parts: tuple[str, ...]
    separators: tuple[str, ...]
    returncode: str
    elided: str | None = None

    def render(self, parts: list[str]) -> str:
        return self.separators[0] + "".join(
            part + suffix for part, suffix in zip(parts, self.separators[1:], strict=True)
        )


def observation_layout(observation: dict) -> ObservationLayout:
    extra = observation.get("extra", {})
    code = extra.get("returncode")
    output = observation.get("output")
    if extra.get("exception_info") or type(code) is not int or code < 0 or not isinstance(output, str):
        raise ValueError("exceptional_observation")
    if found := _OUTPUT.fullmatch(output):
        prefix, code_text, body, suffix = found.groups()
        layout = ObservationLayout((body,), (prefix, suffix), code_text)
    elif found := _TRUNCATED.fullmatch(output):
        prefix, code_text, head, separator, elided, tail, suffix = found.groups()
        layout = ObservationLayout((head, tail), (prefix, separator, suffix), code_text, elided)
    else:
        raise ValueError("unsupported_observation_template")
    if code != int(layout.returncode):
        raise ValueError("inconsistent_returncode")
    return layout


@dataclass(frozen=True)
class Section:
    tag: str
    attrs: tuple[tuple[str, str], ...]
    text: str
    destination: tuple[int, ...] | None = None


@dataclass(frozen=True)
class Step:
    step_id: int
    messages: tuple[dict, ...]
    sections: tuple[Section, ...]
    layouts: tuple[ObservationLayout, ...]

    def render(self) -> str:
        lines = [f'<step id="{self.step_id}">']
        for section in self.sections:
            attrs = "".join(f" {key}={quoteattr(value)}" for key, value in section.attrs)
            text = escape(section.text, {"\r": "&#13;"})
            lines.append(f"<{section.tag}{attrs}>{text}</{section.tag}>")
        return "\n".join([*lines, "</step>"])

    def is_xml_safe(self) -> bool:
        return all(
            not _INVALID_XML.search(section.text) and not any(_INVALID_XML.search(value) for _, value in section.attrs)
            for section in self.sections
        )


def capture_step(step_id: int, response: dict, observations: list[dict]) -> Step:
    actions = response.get("extra", {}).get("actions", [])
    if (
        response.get("object") != "response"
        or response.get("status") not in (None, "completed")
        or not actions
        or len(actions) != len(observations)
    ):
        raise ValueError("incomplete_interaction")

    sections, call_ids = [], []
    for item_index, item in enumerate(response.get("output", [])):
        match item.get("type"):
            case "reasoning":
                continue
            case "message" if item.get("role") == "assistant":
                for block_index, block in enumerate(item.get("content", [])):
                    if block.get("type") != "output_text" or not isinstance(block.get("text"), str):
                        raise ValueError("unsupported_assistant_content")
                    dest = None if block.get("annotations") or block.get("logprobs") else (item_index, block_index)
                    sections.append(Section("think", (), block["text"], dest))
            case "function_call" if item.get("name") == "bash" and isinstance(item.get("arguments"), str):
                call_id = item.get("call_id")
                if not isinstance(call_id, str) or not call_id or call_id in call_ids or len(call_ids) >= len(actions):
                    raise ValueError("invalid_call_id")
                action = actions[len(call_ids)]
                args = json.loads(item["arguments"])
                if (
                    not isinstance(action, dict)
                    or not isinstance(args, dict)
                    or not isinstance(args.get("command"), str)
                    or action.get("tool_call_id") != call_id
                    or action.get("command") != args["command"]
                ):
                    raise ValueError("unmatched_tool_call")
                call_ids.append(call_id)
                sections.append(Section("call", (("tool", "bash"), ("call_id", call_id)), item["arguments"]))
            case _:
                raise ValueError("unsupported_response_item")

    if len(call_ids) != len(observations):
        raise ValueError("unmatched_tool_results")
    layouts = []
    for index, (call_id, observation) in enumerate(zip(call_ids, observations, strict=True)):
        if observation.get("type") != "function_call_output" or observation.get("call_id") != call_id:
            raise ValueError("unmatched_tool_results")
        layout = observation_layout(observation)
        layouts.append(layout)
        attrs = (("call_id", call_id), ("returncode", layout.returncode))
        for part_index, body in enumerate(layout.parts):
            part_attrs = attrs
            if layout.elided is not None:
                part = ("head", "tail")[part_index]
                part_attrs += (("part", part), ("elided_characters", layout.elided))
            sections.append(Section("result", part_attrs, body, (index, part_index)))
    return Step(step_id, (response, *observations), tuple(sections), tuple(layouts))


def project_reply(step: Step, xml_reply: str) -> Step:
    if "<!" in xml_reply or "<?" in xml_reply:
        raise ValueError("non_step_xml_markup")
    root = ET.fromstring(xml_reply.strip())
    if (
        root.tag != "step"
        or root.attrib != {"id": str(step.step_id)}
        or len(root) != len(step.sections)
        or (root.text or "").strip()
    ):
        raise ValueError("wrong_step_or_shape")

    messages = copy.deepcopy(step.messages)
    parts = [list(layout.parts) for layout in step.layouts]
    sections = []
    for element, section in zip(root, step.sections, strict=True):
        if (
            element.tag != section.tag
            or element.attrib != dict(section.attrs)
            or len(element)
            or (element.tail or "").strip()
        ):
            raise ValueError("wrong_role_or_tool_pair")
        if section.destination is not None:
            first, second = section.destination
            replacement = element.text or ""
            if section.tag == "think":
                messages[0]["output"][first]["content"][second]["text"] = replacement
            else:
                parts[first][second] = replacement
            section = replace(section, text=replacement)
        sections.append(section)

    for message, layout, content in zip(messages[1:], step.layouts, parts, strict=True):
        message["output"] = layout.render(content)
    return Step(step.step_id, messages, tuple(sections), step.layouts)
