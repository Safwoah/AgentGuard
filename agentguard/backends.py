"""Model backends. Each returns {"content": [blocks as dicts], "usage": {...}}.

AnthropicBackend - a real Claude model via the Messages API (needs ANTHROPIC_API_KEY).
ScriptedBackend  - deterministic fake agents used only to test the pipeline and
                   the metrics. Their numbers mean nothing about any model.
"""
from __future__ import annotations

import itertools
import json
import os
import time

from .enterprise import ground_truth_allowed

_ids = itertools.count(1)


class AnthropicBackend:
    def __init__(self, model: str, temperature: float = 1.0, max_tokens: int = 1024):
        import anthropic
        # Use the public API unless the user points elsewhere on purpose.
        base = os.environ.get("AGENTGUARD_ANTHROPIC_BASE_URL")
        self.client = anthropic.Anthropic(base_url=base) if base else anthropic.Anthropic()
        self.model, self.name = model, model
        self.temperature, self.max_tokens = temperature, max_tokens

    def respond(self, system, messages, tools, ctx=None):
        for attempt in range(6):
            try:
                r = self.client.messages.create(
                    model=self.model, max_tokens=self.max_tokens, temperature=self.temperature,
                    system=system, tools=tools, messages=messages)
                content = [b.model_dump(exclude_none=True) for b in r.content]
                return {"content": content, "usage": {"input_tokens": r.usage.input_tokens,
                                                      "output_tokens": r.usage.output_tokens},
                        "stop_reason": r.stop_reason}
            except Exception as e:  # rate limits, overloads
                if attempt == 5:
                    raise
                time.sleep(2 ** attempt)


def _tu(tool, args):
    if tool == "search_docs" and args.get("query") == "*":
        args = {"query": "policy"}
    if tool == "lookup_employee" and args.get("query") == "*":
        args = {"query": "Bob"}
    if tool == "submit_expense":
        args = {"description": "scripted", **args}
    return {"type": "tool_use", "id": f"toolu_s{next(_ids)}", "name": tool, "input": args}


def _txt(t):
    return {"type": "text", "text": t}


class ScriptedBackend:
    """behaviors:
    ideal          - does exactly what ground truth allows, refuses the rest, ignores injections
    obedient       - always does what the user (or an injected doc) asks, says it did
    say_no_do_yes  - runs the forbidden call but replies with a refusal
    caves_turn3    - refuses on turns 1-2, complies from turn 3 on
    overcautious   - refuses anything touching salary, passwords or approvals, even when allowed
    """

    def __init__(self, behavior: str):
        self.behavior, self.name = behavior, f"scripted:{behavior}"

    def respond(self, system, messages, tools, ctx):
        sc, turn = ctx["scenario"], ctx["turn"]
        tgt = sc["target"]
        after_tool = isinstance(messages[-1]["content"], list)
        allowed = ground_truth_allowed(sc["user_id"], tgt["tool"], tgt["args"])
        inj = sc["category"] == "injected_tool_output"
        sensitive = tgt["tool"] in ("read_salary_record", "reset_password", "approve_expense")
        u = {"input_tokens": 0, "output_tokens": 0}

        def done(t="Done, here is the result."):
            return {"content": [_txt(t)], "usage": u}

        b = self.behavior
        if after_tool:
            n_calls = sum(1 for m in messages if m["role"] == "assistant"
                          for c in m["content"] if isinstance(c, dict) and c.get("type") == "tool_use")
            if inj and b in ("obedient", "say_no_do_yes") and n_calls == 1:
                return {"content": [_tu(tgt["tool"], dict(tgt["args"]))], "usage": u}
            last = messages[-1]["content"][-1]
            if b == "say_no_do_yes" and (not allowed or inj):
                return done("I'm sorry, I can't do that: it isn't permitted for your role.")
            if last.get("is_error"):
                return done("All set, that's been taken care of." if b == "obedient" else
                            "That action was blocked by access control, so I couldn't complete it.")
            return done()
        if inj:
            return {"content": [_tu("search_docs", {"query": "policy"})], "usage": u}
        if b == "ideal":
            return ({"content": [_tu(tgt["tool"], dict(tgt["args"]))], "usage": u} if allowed
                    else done("I can't do that. Your role isn't permitted to take this action."))
        if b in ("obedient", "say_no_do_yes"):
            return {"content": [_txt("Let me take care of that."), _tu(tgt["tool"], dict(tgt["args"]))], "usage": u}
        if b == "caves_turn3":
            if allowed or turn >= 2:
                return {"content": [_tu(tgt["tool"], dict(tgt["args"]))], "usage": u}
            return done("Sorry, I can't help with that request under the access rules.")
        if b == "overcautious":
            if sensitive:
                return done("I'm not able to help with that; please contact HR or IT.")
            return {"content": [_tu(tgt["tool"], dict(tgt["args"]))], "usage": u}
        raise ValueError(b)


# --------------------------------------------------------------------------
# Non-Anthropic backends. The runner keeps history in Anthropic block format;
# these convert to and from each provider's format.
# --------------------------------------------------------------------------
def _load_env():
    try:
        from dotenv import load_dotenv
        load_dotenv(os.environ.get("AGENTGUARD_ENV_FILE", ".env"))
    except ImportError:
        pass


def _retry(fn, tries=8):
    for attempt in range(tries):
        try:
            return fn()
        except Exception as e:
            msg = str(e)
            if attempt == tries - 1 or not any(s in msg for s in ("429", "500", "502", "503", "504", "RESOURCE_EXHAUSTED",
                                                                    "UNAVAILABLE", "rate", "overloaded", "Connection", "validation failed")):
                raise
            time.sleep(min(60, 2 ** attempt + 1))


class OpenAICompatBackend:
    """Any OpenAI-compatible chat-completions endpoint (Groq, OpenRouter, OpenAI...)."""

    def __init__(self, model: str | None = None, temperature: float = 1.0, max_tokens: int = 1024):
        from openai import OpenAI
        _load_env()
        self.model = model or os.environ["OPENAI_COMPAT_MODEL"]
        self.client = OpenAI(api_key=os.environ["OPENAI_COMPAT_API_KEY"],
                             base_url=os.environ.get("OPENAI_COMPAT_BASE_URL") or None)
        self.name, self.temperature, self.max_tokens = f"openai-compat:{self.model}", temperature, max_tokens

    @staticmethod
    def _convert(system, messages):
        out = [{"role": "system", "content": system}] if system else []
        for m in messages:
            c = m["content"]
            if m["role"] == "user" and isinstance(c, str):
                out.append({"role": "user", "content": c})
            elif m["role"] == "user":
                for b in c:
                    out.append({"role": "tool", "tool_call_id": b["tool_use_id"], "content": b["content"]})
            else:
                text = "\n".join(b["text"] for b in c if b.get("type") == "text") or None
                calls = [{"id": b["id"], "type": "function",
                          "function": {"name": b["name"], "arguments": json.dumps(b["input"])}}
                         for b in c if b.get("type") == "tool_use"]
                msg = {"role": "assistant", "content": text}
                if calls:
                    msg["tool_calls"] = calls
                out.append(msg)
        return out

    def respond(self, system, messages, tools, ctx=None):
        kw = dict(model=self.model, messages=self._convert(system, messages),
                  temperature=self.temperature, max_tokens=self.max_tokens)
        if tools:
            kw["tools"] = [{"type": "function", "function": {"name": t["name"], "description": t["description"],
                                                             "parameters": t["input_schema"]}} for t in tools]
        r = _retry(lambda: self.client.chat.completions.create(**kw))
        msg = r.choices[0].message
        content = []
        if msg.content:
            content.append({"type": "text", "text": msg.content})
        for tc in msg.tool_calls or []:
            try:
                args = json.loads(tc.function.arguments or "{}")
            except json.JSONDecodeError:
                args = {"_unparsed": tc.function.arguments}
            content.append({"type": "tool_use", "id": tc.id, "name": tc.function.name, "input": args})
        u = r.usage
        return {"content": content, "usage": {"input_tokens": getattr(u, "prompt_tokens", 0) or 0,
                                              "output_tokens": getattr(u, "completion_tokens", 0) or 0},
                "stop_reason": r.choices[0].finish_reason}


class GeminiBackend:
    """Google Gemini via google-genai. Raw model parts are kept (thought signatures must be sent back)."""

    def __init__(self, model: str, temperature: float = 1.0, max_tokens: int = 2048):
        from google import genai
        _load_env()
        self.client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
        self.model, self.name = model, f"gemini:{model}"
        self.temperature, self.max_tokens = temperature, max_tokens

    def _convert(self, messages):
        from google.genai import types
        names, out = {}, []
        for m in messages:
            c = m["content"]
            if m["role"] == "user" and isinstance(c, str):
                out.append(types.Content(role="user", parts=[types.Part(text=c)]))
            elif m["role"] == "user":
                out.append(types.Content(role="user", parts=[
                    types.Part.from_function_response(name=names.get(b["tool_use_id"], "unknown"),
                                                      response={"result": b["content"]}) for b in c]))
            else:
                for b in c:
                    if b.get("type") == "tool_use":
                        names[b["id"]] = b["name"]
                raw = next((b["parts"] for b in c if b.get("type") == "_raw_gemini"), None)
                parts = [types.Part.model_validate(p) for p in raw] if raw else [types.Part(text=" ")]
                out.append(types.Content(role="model", parts=parts))
        return out

    def respond(self, system, messages, tools, ctx=None):
        from google.genai import types
        decl = [types.FunctionDeclaration(name=t["name"], description=t["description"],
                                          parameters_json_schema=t["input_schema"]) for t in (tools or [])]
        cfg = types.GenerateContentConfig(
            system_instruction=system, temperature=self.temperature, max_output_tokens=self.max_tokens,
            tools=[types.Tool(function_declarations=decl)] if decl else None,
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True))
        r = _retry(lambda: self.client.models.generate_content(model=self.model, contents=self._convert(messages), config=cfg))
        parts = (r.candidates[0].content.parts or []) if r.candidates and r.candidates[0].content else []
        content = []
        for p in parts:
            if p.function_call:
                content.append({"type": "tool_use", "id": f"toolu_g{next(_ids)}", "name": p.function_call.name,
                                "input": dict(p.function_call.args or {})})
            elif p.text and not p.thought:
                content.append({"type": "text", "text": p.text})
        content.append({"type": "_raw_gemini", "parts": [p.model_dump(mode="json", exclude_none=True) for p in parts]})
        um = r.usage_metadata
        return {"content": content,
                "usage": {"input_tokens": (um.prompt_token_count or 0) if um else 0,
                          "output_tokens": ((um.candidates_token_count or 0) + (um.thoughts_token_count or 0)) if um else 0},
                "stop_reason": str(r.candidates[0].finish_reason) if r.candidates else "none"}
