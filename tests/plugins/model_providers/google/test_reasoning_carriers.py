"""Gemini text-turn signatures survive capture and reach only their route."""

from types import SimpleNamespace
from unittest.mock import patch

from agent.chat_completion_helpers import build_assistant_message
from plugins.model_providers.google.native_adapter import _build_gemini_contents, translate_gemini_response, translate_stream_event
from agent.reasoning_carriers import shape_wire_carriers
from agent.transports.chat_completions import ChatCompletionsTransport


class _Agent:
    stream_delta_callback = _stream_callback = reasoning_callback = None
    verbose_logging = False

    def _extract_reasoning(self, msg):
        from agent.agent_runtime_helpers import extract_reasoning
        return extract_reasoning(self, msg)

    def _strip_think_blocks(self, text):
        return text

    def _needs_thinking_reasoning_pad(self):
        return False

    def _split_responses_tool_id(self, raw):
        return (None, None)

    def _derive_responses_function_call_id(self, call_id, item_id):
        return item_id

    def _deterministic_call_id(self, *a):
        return "call_x"


def _stored(response):
    return build_assistant_message(_Agent(), ChatCompletionsTransport().normalize_response(response), "stop")


def test_gemini_native_text_turn_signature_is_captured_and_replayed_on_the_last_part():
    resp = {"candidates": [{"content": {"parts": [{"text": "thinking", "thought": True},
                                                  {"text": "391", "thoughtSignature": "SIG_TEXT"}]},
                            "finishReason": "STOP"}]}
    stored = _stored(translate_gemini_response(resp, "gemini-3.6-flash"))
    # Streams deliver the signature on a trailing empty-text part.
    chunks = translate_stream_event({"candidates": [{"content": {"parts": [{"text": "", "thoughtSignature": "SIG_S"}]}}]},
                                    "gemini-3.6-flash", {})
    assert [c.choices[0].delta.extra_content for c in chunks] == [{"google": {"thought_signature": "SIG_S"}}]

    history = [{"role": "user", "content": "q"}, stored, {"role": "user", "content": "again"}]
    resumed = [{k: v for k, v in m.items() if k != "extra_content"} for m in history]  # state.db keeps only the record
    for msgs in (history, resumed):
        wire = shape_wire_carriers(msgs, model="gemini-3.6-flash", base_url="https://generativelanguage.googleapis.com/v1beta")
        contents, _ = _build_gemini_contents(wire, is_gemini3=True)
        assert contents[1]["parts"][-1] == {"text": "391", "thoughtSignature": "SIG_TEXT"}


def _chunk(content=None, extra_content=None, finish_reason=None):
    delta = SimpleNamespace(content=content, tool_calls=None, reasoning_content=None, reasoning=None)
    if extra_content is not None:
        delta.extra_content = extra_content
    return SimpleNamespace(choices=[SimpleNamespace(index=0, delta=delta, finish_reason=finish_reason)],
                           model=None, usage=None)


@patch("run_agent.AIAgent._create_request_openai_client")
@patch("run_agent.AIAgent._close_request_openai_client")
def test_gemini_openai_compat_thought_parts_stream_as_reasoning_not_content(_close, create):
    """Vertex / Gemini OpenAI-compat stream thought summaries as ``content`` flagged
    ``extra_content.google.thought``; they are reasoning, and the text-turn signature still replays."""
    from run_agent import AIAgent

    thought = "**Imagining Poetry**\n\nI'm focusing on imagery.\n\n"
    chunks = [_chunk(thought, {"google": {"thought": True}}), _chunk("A stone will never rush"), _chunk(" the stream."),
              _chunk("", {"google": {"thought_signature": "SIG"}}), _chunk(finish_reason="stop")]
    create.return_value.chat.completions.create.return_value = iter(chunks)
    reasoning, text = [], []
    agent = AIAgent(api_key="k", base_url="https://aiplatform.googleapis.com/v1beta1/projects/p/locations/global/endpoints/openapi",
                    model="google/gemini-3-pro", quiet_mode=True, skip_context_files=True, skip_memory=True,
                    stream_delta_callback=text.append, reasoning_callback=reasoning.append)
    agent.api_mode = "chat_completions"
    agent._interrupt_requested = False

    message = agent._interruptible_streaming_api_call({}).choices[0].message

    assert ("".join(reasoning), "".join(text)) == (thought, "A stone will never rush the stream.")
    assert (message.reasoning_content, message.content) == (thought, "A stone will never rush the stream.")
    assert message.extra_content == {"google": {"thought_signature": "SIG"}}
