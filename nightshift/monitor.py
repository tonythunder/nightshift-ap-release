"""Publish each observed work step to the live display and an atomic JSON snapshot."""
import json
import os
import tempfile
import time
from pathlib import Path


class Monitor:
    def __init__(self, root, run_id, stream):
        self.path = root / 'monitor.json'
        self.stream = stream
        self.interactive = bool(stream and getattr(stream, 'isatty', lambda: False)())
        self.state = dict(run_id=run_id, status='RUNNING', current_step=None, steps=0,
                          received=0, processed=0, exceptions=0, duplicates=0, current_file=None,
                          taint=None, policy_stamp=None, reason_code=None, last_decision=None)

    def update(self, event, fields, steps):
        state = self.state
        state.update(current_step=event, steps=steps, at_utc=fields['at_utc'])
        if 'file' in fields:
            state.update(current_file=fields['file'], taint=fields.get('taint'))
        if event == 'FILE_INGESTED':
            state['received'] += 1
            state.update(policy_stamp=None, reason_code=None)
        elif event == 'DOCUMENT_DECIDED':
            reason = fields.get('reason_code') or fields['status']
            stamp = fields.get('policy_stamp') or ('ALLOW' if reason == 'POSTED' else 'BLOCK')
            state['processed'] += 1
            if reason == 'DUPLICATE_SKIPPED':
                state['duplicates'] += 1
            elif stamp == 'BLOCK':
                state['exceptions'] += 1
            state.update(policy_stamp=stamp, reason_code=reason,
                         last_decision=dict(file=state['current_file'], policy_stamp=stamp,
                                            reason_code=reason, reason=fields.get('reason')))
        elif event == 'RUN_COMPLETED':
            state['status'] = 'COMPLETED'
        elif event in ('WATCHDOG_TRIP', 'RUN_KILLED', 'RUN_FAILED'):
            state.update(status={'WATCHDOG_TRIP':'STOPPING', 'RUN_KILLED':'KILLED',
                                 'RUN_FAILED':'FAILED'}[event],
                         policy_stamp='BLOCK', reason_code=fields.get('reason_code', event))
        payload = json.dumps(state, ensure_ascii=True, sort_keys=True)
        self._replace(payload)
        if self.stream is not None:
            print(self._display() if self.interactive else payload, file=self.stream, flush=True)

    def _display(self):
        state = self.state
        def label(value):
            return '-' if value is None else json.dumps(value, ensure_ascii=True)[1:-1]
        decision = state['last_decision'] or {}
        return '\n'.join([
            f"Nightshift AP  {state['status']}  |  {state['current_step']}  |  step {state['steps']}",
            f"Processed {state['processed']}/{state['received']} received  |  "
            f"Exceptions {state['exceptions']}  |  Duplicates {state['duplicates']}",
            f"File {label(state['current_file'])}  |  Taint {label(state['taint'])}  |  "
            f"Policy {label(state['policy_stamp'])} {label(state['reason_code'])}",
            f"Last decision  {label(decision.get('file'))}  {label(decision.get('reason_code'))}  "
            f"{label(decision.get('reason'))}",
        ])

    def _replace(self, payload):
        with tempfile.NamedTemporaryFile('w', encoding='utf-8', dir=self.path.parent,
                                         prefix='.monitor-', suffix='.tmp', delete=False) as tmp:
            temp = Path(tmp.name)
            try:
                tmp.write(payload + '\n')
            except BaseException:
                tmp.close()
                temp.unlink(missing_ok=True)
                raise
        try:
            # Windows can momentarily deny replacement while a viewer reads the snapshot.
            for attempt in range(11):
                try:
                    os.replace(temp, self.path)
                    return
                except PermissionError:
                    if attempt == 10:
                        raise
                    time.sleep(0.005)
        finally:
            temp.unlink(missing_ok=True)
