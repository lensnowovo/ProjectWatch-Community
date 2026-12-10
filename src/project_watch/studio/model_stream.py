"""Read a complete OpenAI SSE reply without treating partial output as a result."""
import json

# Provider-declared ends of a complete reply. Beyond the OpenAI values, the GLM
# endpoint documents sensitive (safety review), network_error (inference failed)
# and model_context_window_exceeded: each is a conclusive answer that there is no
# usable result, which the caller names; none is an uncertain transport outcome.
# https://docs.bigmodel.cn/api-reference/%E6%A8%A1%E5%9E%8B-api/%E5%AF%B9%E8%AF%9D%E8%A1%A5%E5%85%A8
FINISHES = frozenset({'stop', 'length', 'content_filter', 'sensitive', 'network_error',
                      'model_context_window_exceeded'})


class IncompleteStream(ValueError):
    """No conclusive complete response; callers must not automatically resend."""

    def __init__(self, reason, finish=None):
        super().__init__(reason)
        self.finish = finish  # The provider's undocumented end value, for diagnostics only.
        self.shape = {}  # Counts of what arrived before the break; never reply text.


def _tail_unique_pct(parts, window=4000, size=20):
    """Share of distinct 20-character pieces in the tail; low means the model looped.

    A rough signal: a repeat longer than about 1,000 characters still reads high.
    """
    tail, length = [], 0
    for part in reversed(parts):
        tail.append(part)
        length += len(part)
        if length >= window:
            break
    text = ''.join(reversed(tail))[-window:]
    pieces = [text[i:i + size] for i in range(0, len(text) - size + 1, size)]
    return round(100 * len(set(pieces)) / len(pieces)) if pieces else None


# A reply whose latest RUNAWAY_WINDOW characters are almost all one repeated piece has
# stopped saying anything: a live round spent 24 minutes reading 131,072 tokens of blank
# lines to the output cap. Reading stops there and the reply counts as cut off.
RUNAWAY_WINDOW = 16_000
RUNAWAY_CHECK_EVERY = 4_000
RUNAWAY_UNIQUE_PCT = 3


def _runaway(parts):
    """Whether the tail of a channel is a loop (checked against a full window only)."""
    if sum(map(len, parts)) < RUNAWAY_WINDOW + RUNAWAY_CHECK_EVERY:
        return False
    unique = _tail_unique_pct(parts, window=RUNAWAY_WINDOW)
    return unique is not None and unique <= RUNAWAY_UNIQUE_PCT


def _joined(parts):
    """The streamed text; emoji halves sent in separate events are paired back into one character."""
    text = ''.join(parts)
    if any('\ud800' <= ch <= '\udfff' for ch in text):
        text = text.encode('utf-16-le', 'surrogatepass').decode('utf-16-le', 'surrogatepass')
    return text


def read_completion(response, limit, observe, identify=None):
    """Normalize SSE to the existing journal response, preserving usage.

    No socket deadline or model retries. Line reads are size bounded; comment
    heartbeats count as transport activity, never as a completed model answer.
    """
    content, reasoning = [], []
    try:
        return _read(response, limit, observe, identify, content, reasoning)
    except IncompleteStream as exc:
        for name, parts in (('content', content), ('reasoning', reasoning)):
            exc.shape[name + '_chars'] = sum(map(len, parts))
            unique = _tail_unique_pct(parts)
            if unique is not None:
                exc.shape[name + '_tail_unique_pct'] = unique
        raise


def _read(response, limit, observe, identify, content, reasoning):
    event_bytes = 0
    decoded_bytes = 0
    event = []
    finish = None
    usage = None
    identity = {}
    done = False
    runaway, stopped, unchecked = None, False, {'content': 0, 'reasoning_content': 0}
    while not done:
        raw = response.readline(limit - event_bytes + 1)
        if not raw:
            raise IncompleteStream('missing_end')
        event_bytes += len(raw)
        observe(len(raw))
        if event_bytes > limit:
            raise IncompleteStream('oversized_stream')
        try:
            line = raw.decode('utf-8').rstrip('\r\n')
        except UnicodeDecodeError as exc:
            raise IncompleteStream('invalid_encoding') from exc
        if line.startswith('data:'):
            event.append(line[5:].removeprefix(' '))
        elif line == '' and event:
            data, event = '\n'.join(event), []
            event_bytes = 0
            if data == '[DONE]':
                done = True
                continue
            try:
                chunk = json.loads(data)
            except ValueError as exc:
                raise IncompleteStream('invalid_event') from exc
            if not isinstance(chunk, dict) or 'error' in chunk:
                raise IncompleteStream('error_event')
            for key in ('id', 'request_id', 'model', 'created'):
                if key in chunk:
                    identity[key] = chunk[key]
            if identify:
                identify(chunk.get('request_id') or chunk.get('id'))
            if isinstance(chunk.get('usage'), dict):
                usage = chunk['usage']
            choices = chunk.get('choices', [])
            if not isinstance(choices, list):
                raise IncompleteStream('invalid_choices')
            for choice in choices:
                if not isinstance(choice, dict) or choice.get('index', 0) != 0:
                    raise IncompleteStream('unexpected_choice')
                delta = choice.get('delta') or {}
                if not isinstance(delta, dict) or delta.get('tool_calls'):
                    raise IncompleteStream('unexpected_delta')
                for key, target in (('content', content), ('reasoning_content', reasoning)):
                    value = delta.get(key)
                    if value is not None:
                        if not isinstance(value, str) or (finish is not None and value):
                            raise IncompleteStream('invalid_delta')
                        # A provider may escape an emoji as two halves in separate events.
                        decoded_bytes += len(value.encode('utf-8', 'surrogatepass'))
                        if decoded_bytes > limit:
                            raise IncompleteStream('oversized_stream')
                        if value:
                            target.append(value)
                            unchecked[key] += len(value)
                            if unchecked[key] >= RUNAWAY_CHECK_EVERY:
                                unchecked[key] = 0
                                if _runaway(target):
                                    runaway = {'channel': key, 'chars': sum(map(len, target))}
                end = choice.get('finish_reason')
                if end is not None:
                    if finish is not None:
                        raise IncompleteStream('invalid_finish')  # a second end, not an unknown value
                    if not isinstance(end, str) or end not in FINISHES:
                        raise IncompleteStream('invalid_finish', end if isinstance(end, str) else None)
                    finish = end
            if runaway and finish is None:
                # A complete, conclusive answer that there is no usable result: the reply is
                # recorded as cut off (finish 'length'), never as an unknown, and not resent.
                # Leaving the response closes the connection, which ends generation.
                finish, stopped = 'length', True
                break
        elif line == '':
            event_bytes = 0  # Comments/heartbeats do not accumulate in memory.
    if finish is None:
        raise IncompleteStream('missing_finish')
    result = {**identity, 'choices': [{'index': 0, 'finish_reason': finish,
              'message': {'role': 'assistant', 'content': _joined(content),
                          'reasoning_content': _joined(reasoning)}}]}
    if usage is not None:
        result['usage'] = usage
    if stopped:
        result['runaway_stopped'] = runaway  # counts only, never reply text
    from project_watch.studio.execution import escape_lone_surrogates
    # Text without surrogates encodes exactly as before; a half left unpaired is kept as its escape.
    encoded = escape_lone_surrogates(json.dumps(result, ensure_ascii=False)).encode('utf-8')
    if len(encoded) > limit:
        raise IncompleteStream('oversized_stream')
    return encoded
