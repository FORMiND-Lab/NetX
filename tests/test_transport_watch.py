import json
from benchmarks.transport import TransportWatch
from benchmarks.gpt_agent import run_status


def append(path,event):
    with path.open('a') as f:f.write(json.dumps(event)+'\n')


def error(path):append(path,{'type':'error','message':'Reconnecting... waiting for network (Connection failed: error sending request)'})


def test_only_sustained_recent_explicit_transport_failures_abort(tmp_path):
    path=tmp_path/'events.jsonl';watch=TransportWatch(window=10,recent=5)
    error(path);assert watch.observe(path,0) is None
    error(path);assert watch.observe(path,6) is None
    error(path);reason=watch.observe(path,11)
    assert reason and reason['observed_error_events']==3
    assert run_status([],False,-9,[],'opened',reason)=='infrastructure-error'
    assert run_status([{'status':'proved'}],False,-9,[],'opened',reason)=='proved'


def test_silence_and_stale_retries_do_not_abort(tmp_path):
    path=tmp_path/'events.jsonl';path.write_text('');watch=TransportWatch(window=10,recent=5)
    assert watch.observe(path,10000) is None
    for _ in range(3):error(path)
    assert watch.observe(path,10001) is None
    assert watch.observe(path,20000) is None


def test_real_tool_activity_resets_the_transport_failure_window(tmp_path):
    path=tmp_path/'events.jsonl';watch=TransportWatch(window=10,recent=5)
    for _ in range(3):error(path)
    assert watch.observe(path,0) is None
    append(path,{'type':'item.started','item':{'type':'mcp_tool_call','server':'netx','tool':'invoke'}})
    assert watch.observe(path,11) is None
    assert watch.observe(path,10000) is None
    error(path);assert watch.observe(path,10001) is None


def test_symbolic_tool_errors_and_unrelated_client_errors_do_not_abort(tmp_path):
    path=tmp_path/'events.jsonl';watch=TransportWatch(window=10,recent=5)
    for t in (0,11,22):
        append(path,{'type':'item.completed','item':{'type':'mcp_tool_call','error':'workspace routing discovery failed'}})
        append(path,{'type':'error','message':'symbolic backend timeout'})
        assert watch.observe(path,t) is None


def test_partial_jsonl_is_only_observed_once_complete(tmp_path):
    path=tmp_path/'events.jsonl';watch=TransportWatch(window=10,recent=5)
    text=json.dumps({'type':'error','message':'workspace routing discovery failed'})
    path.write_text(text[:15]);assert watch.observe(path,0) is None
    with path.open('a') as f:f.write(text[15:]+'\n')
    assert watch.observe(path,1) is None
    assert watch.errors==1
    assert watch.observe(path,2) is None and watch.errors==1


def test_partial_utf8_and_unstructured_lines_do_not_crash_the_watch(tmp_path):
    path=tmp_path/'events.jsonl';watch=TransportWatch()
    text=json.dumps({'type':'item.completed','item':{'type':'agent_message','text':'继续'}},ensure_ascii=False).encode()
    split=text.index('继'.encode())+1;path.write_bytes(text[:split])
    assert watch.observe(path,0) is None
    with path.open('ab') as f:f.write(text[split:]+b'\n[]\nnull\n{"type":"turn.failed","error":null}\n')
    assert watch.observe(path,1) is None
