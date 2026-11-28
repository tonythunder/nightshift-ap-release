import argparse
import json
import sys
from pathlib import Path
from .runtime import DEFAULT_MAX_SECONDS, DEFAULT_MAX_STEPS, request_stop, run, validate_limits, stop_path
from .post import process
from .trace import replay


def sandbox_path(value):
    base = Path.cwd()/'sandbox'
    relative = Path(value)
    if relative.is_absolute() or relative.anchor or '..' in relative.parts or not relative.parts or relative.parts[0] != 'sandbox':
        raise argparse.ArgumentTypeError('use sandbox or a relative subdirectory sandbox/NAME')
    path = Path.cwd()/relative
    if base.is_symlink() or path.resolve() != path or not path.is_relative_to(base):
        raise argparse.ArgumentTypeError('sandbox must stay inside the local sandbox tree')
    return path


def main():
    parser=argparse.ArgumentParser(description='Nightshift AP local sandbox')
    sub=parser.add_subparsers(dest='action',required=True)
    for command in ('empty','stop','run','replay'):
        group=sub.add_parser(command)
        group.add_argument('--sandbox',type=sandbox_path,default='sandbox')
        if command in ('run','empty','stop'):
            group.add_argument('--stop-file', default='STOP', help='marker inside the selected sandbox')
        if command in ('run','empty'):
            group.add_argument('--max-steps', type=int, default=DEFAULT_MAX_STEPS,
                               help='maximum number of audited work steps')
            group.add_argument('--max-seconds', type=float, default=DEFAULT_MAX_SECONDS,
                               help='maximum wall-clock seconds for this run')
        if command=='run':
            group.add_argument('--batch',type=Path,required=True)
            group.add_argument('--threshold-cents',type=int,default=1_000_000)
    args=parser.parse_args()
    if args.action in ('run','empty','stop'):
        try:
            stop_path(args.sandbox, args.stop_file)
            if args.action != 'stop':
                validate_limits(args.max_steps, args.max_seconds)
        except ValueError as exc:
            parser.error(str(exc))
    if args.action=='stop':
        request_stop(args.sandbox, args.stop_file)
        return
    if args.action=='replay':
        print(json.dumps(replay(args.sandbox)))
        return
    options = dict(stop_file=args.stop_file, max_steps=args.max_steps, max_seconds=args.max_seconds,
                   monitor_stream=sys.stderr)
    if args.action=='run':
        if args.threshold_cents<0:
            parser.error('threshold must be nonnegative')
        events=process(args.batch,args.sandbox,threshold_cents=args.threshold_cents,**options)
    else:
        events=run(args.sandbox,lambda *args: None,**options)
    for row in events:
        print(json.dumps({**row,'detail':json.loads(row['detail'])},sort_keys=True))
    if events[-1]['event']=='RUN_KILLED':
        raise SystemExit(2)


if __name__=='__main__':
    main()
