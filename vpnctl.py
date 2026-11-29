#!/usr/bin/env python3
"""Bilingual command-line interface for opt-in Ansible VPN infrastructure operations."""
import argparse
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

BASE = Path(__file__).resolve().parent
MESSAGES = {
 'en': {
  'description':'Safely manage SSH-accessible servers with Ansible',
  'list':'Configured hosts (example inventory unless edited):',
  'missing':'Ansible not found. Install: python3 -m pip install -r requirements.txt',
  'ask': 'Type APPLY to run a modifying playbook: ',
  'cancel':'Cancelled; no changes made.',
  'dry':'Check mode selected. No intended changes will be applied.',
  'notice':'Review inventory and secrets before contacting hosts.',
  'host':'Use --host to select one server; --all requires explicit confirmation.',
  'noop':'Missing --apply for this modifying action. No changes made.',
 },
 'ru': {
  'description':'Безопасное управление серверами по SSH через Ansible',
  'list':'Настроенные узлы (пример, пока не заполнен inventory):',
  'missing':'Ansible не найден. Установка: python3 -m pip install -r requirements.txt',
  'ask': 'Введите APPLY для запуска изменяющего сценария: ',
  'cancel':'Отменено, изменений нет.',
  'dry':'Режим проверки. Изменения не должны применяться.',
  'notice':'Проверьте inventory и секреты перед подключением к серверам.',
  'host':'Укажите один сервер через --host; для всех нужен --all.',
  'noop':'Для изменения требуется --apply. Изменений нет.',
 }
}
PLAYBOOKS = {'ping':'ping.yml', 'status':'status.yml', 'backup':'backup.yml', 'clock':'clock.yml', 'discover':'discover.yml', 'bootstrap':'bootstrap.yml', 'stage':'stage.yml', 'activate':'activate.yml', 'publish-subscriptions':'publish-subscriptions.yml'}
OFFLINE_COMMANDS = {'doctor': ('tools.doctor', 'main'), 'keys': ('tools.keygen', 'main'),
                    'validate': ('tools.verify', 'main'), 'plan': ('tools.plan', 'main'),
                    'subscriptions': ('tools.subscriptions', 'main'),
                    'monitor': ('tools.monitor', 'main')}

def parse():
 p=argparse.ArgumentParser(description='vpnctl / Console for Ansible infrastructure', allow_abbrev=False)
 p.add_argument('--lang', choices=['ru','en'], default=os.environ.get('VPNCTL_LANG','ru'))
 p.add_argument('--inventory', default='inventory/hosts.yml')
 sub=p.add_subparsers(dest='command',required=True)
 sub.add_parser('hosts',help='Show inventory file (no connections)')
 for command, helptext in [('doctor','Inspect this computer (offline)'), ('keys','Create local UUID/short ID and optional Reality keys'), ('validate','Validate topology offline'), ('plan','Print offline deployment plan'), ('subscriptions','Private subscription registry, URLs and bundles / Подписки'), ('monitor','Read-only endpoint health checks / Мониторинг')]:
  sub.add_parser(command, help=helptext)
 renderer=sub.add_parser('render',help='Generate Xray/NGINX configs OFFLINE from private topology')
 renderer.add_argument('--topology',required=True)
 renderer.add_argument('--output',required=True)
 for cmd in PLAYBOOKS:
  s=sub.add_parser(cmd)
  s.add_argument('--host',help='Limit to one inventory hostname')
  s.add_argument('--all',action='store_true',help='Target all configured hosts')
  s.add_argument('--apply',action='store_true',help='Perform write operations (backup, clock)')
  s.add_argument('--check',action='store_true',help='Ansible check mode')
  s.add_argument('--yes',action='store_true',help='Skip interactive confirmation for apply')
  s.add_argument('--confirm-fresh-vps',action='store_true',help='Explicit confirmation for fresh VPS bootstrap/stage')
  s.add_argument('--bundle',help='Local bundle path (stage or publish-subscriptions)')
 return p.parse_args()

def main():
 # Parse the actual subcommand after global options. An inventory filename or
 # host alias named "keys" must never trigger credential generation.
 prefix=argparse.ArgumentParser(add_help=False, allow_abbrev=False)
 prefix.add_argument('--lang', choices=['ru','en'], default=os.environ.get('VPNCTL_LANG','ru'))
 prefix.add_argument('--inventory', default='inventory/hosts.yml')
 prefix.add_argument('command', nargs='?')
 prefix.add_argument('parameters', nargs=argparse.REMAINDER)
 selected, unknown=prefix.parse_known_args(sys.argv[1:])
 if not unknown and selected.command in OFFLINE_COMMANDS:
  from importlib import import_module
  module, func=OFFLINE_COMMANDS[selected.command]
  params=selected.parameters
  if selected.command in ('doctor','subscriptions','monitor') and not any(p == '--lang' or p.startswith('--lang=') for p in params):
   params=['--lang',selected.lang]+params
  return getattr(import_module(module),func)(params)
 a=parse(); t=MESSAGES[a.lang]
 if a.command=='render':
  from tools.render_topology import main as render_main
  return render_main(['--topology',a.topology,'--output',a.output])
 inventory=(BASE/a.inventory).resolve()
 if not inventory.is_file():
  print(f'Inventory not found: {inventory}',file=sys.stderr);return 2
 if a.command=='hosts':
  print(t['list']); print(inventory.read_text());return 0
 if not a.host and not a.all:
  print(t['host'],file=sys.stderr);return 2
 if a.host and a.all:
  print('--host and --all are mutually exclusive',file=sys.stderr);return 2
 modifying = a.command in ('backup','clock','bootstrap','stage','activate','publish-subscriptions')
 if modifying and not a.apply and not a.check:
  print(t['noop']);return 2
 if a.command in ('bootstrap','stage','activate'):
  if a.all or not a.host or not a.confirm_fresh_vps or a.check or not a.apply or a.yes:
   print('Bootstrap/stage/activate requires one --host, --confirm-fresh-vps and --apply, with interactive confirmation; no --all, --check or --yes.',file=sys.stderr)
   return 2
 if a.command == 'stage' and (not a.bundle or not (Path(a.bundle).resolve() / a.host / 'xray.json').is_file()):
  print('Stage requires --bundle with xray.json matching --host',file=sys.stderr);return 2
 if a.command == 'publish-subscriptions':
  if (not a.host or a.host == 'all' or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,63}',a.host)
      or a.all or a.check or not a.apply):
   print('publish-subscriptions requires one exact --host and --apply; no --all or --check. / Нужны один --host и --apply.',file=sys.stderr);return 2
  try:
   if not a.bundle:
    raise ValueError
   raw_bundle=Path(a.bundle).expanduser()
   if '..' in raw_bundle.parts:
    raise ValueError
   # Keep path components intact so symlink checks cannot be bypassed by
   # resolve(). The standalone helper rechecks this path before publication.
   publication_bundle=Path(os.path.abspath(raw_bundle))
   if (any(part.is_symlink() for part in (*publication_bundle.parents,publication_bundle))
       or (publication_bundle/'manifest.json').is_symlink()
       or not (publication_bundle/'manifest.json').is_file()):
    raise ValueError
  except (OSError,ValueError):
   print('publish-subscriptions requires --bundle with manifest.json. / Нужен --bundle с manifest.json.',file=sys.stderr);return 2
 if a.command not in ('stage','publish-subscriptions') and a.bundle:
  print('--bundle is only valid for stage or publish-subscriptions',file=sys.stderr);return 2
 if a.command == 'backup' and a.check:
  print('Backup is not meaningful in --check mode / Резервная копия не создаётся в --check',file=sys.stderr);return 2
 if a.command in ('ping','status','discover') and a.apply:
  print('--apply not used for read-only operations',file=sys.stderr);return 2
 if not shutil.which('ansible-playbook'):
  print(t['missing'],file=sys.stderr);return 2
 print(t['notice'])
 if a.check: print(t['dry'])
 if modifying and not a.check and not a.yes:
  if input(t['ask']).strip()!='APPLY':
   print(t['cancel']);return 1
 cmd=['ansible-playbook','-i',str(inventory),str(BASE/'playbooks'/PLAYBOOKS[a.command])]
 if a.host:cmd+=['--limit',a.host]
 if a.command in ('stage','publish-subscriptions'):
  import json
  bundle=publication_bundle if a.command=='publish-subscriptions' else Path(a.bundle).resolve()
  cmd+=['--extra-vars',json.dumps({'vpnctl_bundle':str(bundle)})]
 if a.check:cmd+=['--check','--diff']
 print('Executing:', ' '.join(cmd),flush=True)
 return subprocess.run(cmd,cwd=BASE,check=False).returncode

if __name__=='__main__':sys.exit(main())
