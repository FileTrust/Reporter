"""Compatibility entrypoint for explicit network settings updates.

The running Reporter checks daily and only notifies. Use network-config.py for
check, status, apply and rollback; activation requires a stopped Reporter.
"""
from pathlib import Path
from ft_network_config import check,apply,status,cli

def refresh(base_dir,*,contracts_dir=None,timeout=30):
    base=Path(base_dir);result=check(base,base,force=True)
    if result['state'] not in {'available','current'}:return [],'Network settings could not be validated; saved settings retained.'
    try:return apply(base,base),''
    except Exception:return [],'Stop the Reporter before applying network settings.'

def read_state(base_dir):return status(base_dir)
if __name__=='__main__':raise SystemExit(cli(Path(__file__).resolve().parent))
