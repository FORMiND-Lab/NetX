"""Stop a model trial on sustained, explicitly observed transport failures.

Silence, long reasoning and slow symbolic tools never trigger this guard.
The original evidence and planned case remain in the experiment denominator.
"""
from __future__ import annotations
import json


class TransportWatch:
    def __init__(self, window=300., minimum_errors=3, recent=90.):
        self.window=window;self.minimum_errors=minimum_errors;self.recent=recent
        self.position=0;self.pending=b'';self.first=None;self.last=None;self.errors=0

    def observe(self,path,now):
        if not path.exists():return None
        with path.open('rb') as stream:
            stream.seek(self.position);chunk=stream.read();self.position=stream.tell()
        lines=(self.pending+chunk).split(b'\n');self.pending=lines.pop()
        for line in lines:
            try:event=json.loads(line)
            except ValueError:continue
            if not isinstance(event,dict):continue
            item=event.get('item',{});kind=event.get('type')
            if not isinstance(item,dict):item={}
            if (kind=='turn.completed' or kind in ('item.started','item.completed') and
                item.get('type') in ('mcp_tool_call','agent_message','reasoning')):
                self.first=None;self.last=None;self.errors=0
                continue
            message=None
            if kind=='error':message=event.get('message')
            elif kind=='turn.failed' and isinstance(event.get('error'),dict):message=event['error'].get('message')
            elif kind=='item.completed' and item.get('type')=='error':message=item.get('message')
            if not isinstance(message,str):continue
            markers=('workspace routing discovery failed','connection failed: error sending request',
                     'stream disconnected before completion')
            if any(marker in message.lower() for marker in markers):
                if self.first is None:self.first=now
                self.last=now;self.errors+=1
        if (self.first is not None and self.errors>=self.minimum_errors and
            now-self.first>=self.window and now-self.last<=self.recent):
            return {'reason':'sustained explicit model transport failures',
                    'observed_error_events':self.errors,'window_seconds':now-self.first,
                    'last_error_age_seconds':now-self.last}
        return None
