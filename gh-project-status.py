#!/usr/bin/env python3
"""Read-only GitHub Projects and Claude Code status for a narrow terminal pane."""
import argparse
import collections
import functools
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time
import unicodedata as ud

# Status aliases, in display order. ANSI colours are optional.
STATES = [
    ('blocked,on hold', '!', 31, 'blocked'),
    ('in progress,active,doing', '◉', 33, 'active'),
    ('in review,review,testing', '◆', 34, 'review'),
    ('todo,to do,ready,queued', '○', 37, 'todo'),
    ('', '?', 37, 'other'),
    ('done,completed,closed', '✓', 32, 'done'),
    ('backlog', '·', 90, 'backlog'),
]
ALIASES = {s: n for n, (names, *_) in enumerate(STATES)
           for s in names.split(',') if s}
ISSUE_REF = re.compile(r'(?<![\w/.-])([\w.-]+/[\w.-]+)#(\d+)\b', re.I | re.ASCII)
SHORT_REF = re.compile(r'(?<![\w/.-])#(\d+)\b', re.ASCII)
ISSUE_URL = re.compile(r'https?://github\.com/([\w.-]+/[\w.-]+)/(?:issues|pull)/(\d+)\b', re.I | re.ASCII)


def clean(text):
    # Private-use characters are Nerd Font glyphs: printable on the terminal, not to Python.
    return ''.join(c for c in ' '.join(str(text).split())
                   if c.isprintable() or ud.category(c) == 'Co')


def clip(text, width):
    # Keep the indentation, but collapse embedded line breaks and control chars.
    text = str(text)
    indent = len(text) - len(text.lstrip(' '))
    text = ' ' * indent + clean(text)
    if width <= 0:
        return ''
    def cells(c):
        return 0 if ud.category(c).startswith('M') else 2 if ud.east_asian_width(c) in ('W', 'F') else 1
    if sum(map(cells, text)) <= width:
        return text
    out = ''
    for c in text:
        n = cells(c)
        if n > width - 1:
            break
        out += c
        width -= n
    return out + '…'


def read_json(path):
    try:
        with path.open(encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return None  # Claude may be updating this file concurrently.


def safe_id(value):
    return isinstance(value, str) and bool(re.fullmatch(r'[A-Za-z0-9_-]+', value))


def repo_name(value):
    if isinstance(value, dict):
        value = value.get('nameWithOwner') or value.get('url') or value.get('name') or ''
    value = str(value or '').rstrip('/')
    return re.sub(r'^https?://github\.com/', '', value, flags=re.I)


def abbreviations(names, least=3):
    """Shortest prefix of each name, at least `least` characters, that no other name starts with."""
    names = set(names)
    short = {}
    for n in names:
        k = min(least, len(n))
        while k < len(n) and any(o != n and o.startswith(n[:k]) for o in names):
            k += 1
        short[n] = n[:k]
    return short


def issue_key(item):
    content = item.get('content') or {}
    repo = repo_name(content.get('repository') or item.get('repository'))
    number = content.get('number')
    if '/' in repo and number:
        try:
            return repo.casefold(), int(number)
        except (ValueError, TypeError):
            pass
    return None


def references(text):
    text = str(text or '')
    return {(r.casefold(), int(n)) for pat in (ISSUE_REF, ISSUE_URL)
            for r, n in pat.findall(text)}


def unref(text, key):
    """The text without its references to key: the ticket line above already names it."""
    if key is None:
        return text
    repo, orig = key[0], text
    def drop(m):
        r = m.group(1) if m.re is not SHORT_REF else repo
        return '' if (r.casefold(), int(m.group(m.re.groups))) == key else m.group(0)
    for pat in (ISSUE_URL, ISSUE_REF, SHORT_REF):
        text = pat.sub(drop, text)
    text = re.sub(r'\(\s*\)|\[\s*\]', '', text)
    text = re.sub(r'\s+([,:;)\]])', r'\1', re.sub(r'\s{2,}', ' ', text))
    return text.strip(' -–—:·,;') or orig  # nothing but the reference: keep it


def link(text, keys, cwd):
    """The one board issue the text names: owner/repo#N or a link, else #N in a repo of cwd."""
    refs = references(text)
    if not refs and cwd:
        repos = remote_repos(cwd)
        refs = {(r, int(n)) for n in SHORT_REF.findall(str(text or '')) for r in repos} & keys
    key = next(iter(refs)) if len(refs) == 1 else None
    return key if key in keys else None


def pid_alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)  # Check only, never send a signal.
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def live_processes():
    """(pid namespace, pid in that namespace, start time) of every process we may inspect."""
    # ponytail: one /proc scan per refresh, cheap at desktop process counts
    live = set()
    for d in os.listdir('/proc'):
        if not d.isdigit():
            continue
        try:
            ns = os.readlink(f'/proc/{d}/ns/pid')
            with open(f'/proc/{d}/stat') as f:
                start = f.read().rpartition(')')[2].split()[19]
            with open(f'/proc/{d}/status') as f:
                inner = next(l.split()[-1] for l in f if l.startswith('NSpid:'))
        except (OSError, StopIteration, IndexError):
            continue
        live.add((ns, inner, start))
    return live


def session_alive(s, live):
    """True or False when the session file names its PID namespace, None when it does not."""
    domain, start, pid = s.get('pidDomain'), s.get('procStart'), s.get('pid')
    if not (isinstance(domain, str) and start and isinstance(pid, int)):
        return None
    # pidDomain is 'linux:<machine id>:pid:[<inode>]'; the machine id is empty in some containers.
    return ('pid:' + domain.rpartition(':pid:')[2], str(pid), str(start)) in live


def task_files(root, session):
    sid = session.get('sessionId') or session.get('session_id')
    if not safe_id(sid):
        return []
    # Claude versions have used both full session IDs and shorter list IDs.
    ids = [session.get('taskListId'), session.get('task_list_id'), sid,
           'session-' + sid, 'session-' + sid.split('-')[0]]
    for list_id in dict.fromkeys(i for i in ids if safe_id(i)):
        tasks = [read_json(p) for p in sorted((root / 'tasks' / list_id).glob('*.json'))]
        tasks = [t for t in tasks if isinstance(t, dict) and 'status' in t]
        if tasks:
            return tasks
    # Legacy TodoWrite snapshots; the primary agent's list takes precedence.
    legacy = root / 'todos'
    for path in [legacy / (sid + '.json'), legacy / (sid + '-agent-' + sid + '.json'),
                 *sorted(legacy.glob(sid + '-agent-*.json'))]:
        data = read_json(path)
        if isinstance(data, dict):
            data = data.get('todos')
        if isinstance(data, list) and data:
            return [t for t in data if isinstance(t, dict)]
    return []


def transcript_todos(root, session):
    """Best-effort fallback for TodoWrite in recent assistant tool calls."""
    sid = session.get('sessionId') or session.get('session_id')
    if not safe_id(sid):
        return []
    paths = list((root / 'projects').glob('*/' + sid + '.jsonl'))
    for path in paths:
        lines = tail_lines(path)
        for line in reversed(lines):
            if b'TodoWrite' not in line:
                continue
            try:
                record = json.loads(line)
            except (ValueError, UnicodeError):
                continue
            if not isinstance(record, dict) or record.get('type') != 'assistant':
                continue
            message = record.get('message') or {}
            blocks = message.get('content') if isinstance(message, dict) else None
            if not isinstance(blocks, list):
                continue
            for block in reversed(blocks):
                if not isinstance(block, dict) or block.get('type') != 'tool_use' or block.get('name') != 'TodoWrite':
                    continue
                args = block.get('input') or {}
                todos = args.get('todos') if isinstance(args, dict) else None
                if isinstance(todos, list):
                    return [t for t in todos if isinstance(t, dict)]
    return []


def tail_lines(path, size=2 * 1024 * 1024):
    try:
        with path.open('rb') as f:
            f.seek(0, os.SEEK_END)
            start = max(0, f.tell() - size)
            f.seek(start)
            if start:
                f.readline()
            return f.read().splitlines()
    except OSError:
        return []


# Tool input fields that say what a call is about, most telling first.
TOOL_ARGS = ('description', 'command', 'file_path', 'pattern', 'path', 'query', 'url', 'skill', 'prompt')


def last_action(log, size=1024 * 1024):
    """The latest step in a transcript: '▸ Tool what' while a call runs, 'after Tool what' once its
    result is in, with the agent's latest words in front when newer; 'thinking' after a prompt with
    nothing yet; None once the turn has ended."""
    results, said = set(), None
    for line in reversed(tail_lines(log, size)):
        if b'"assistant"' not in line and b'"user"' not in line:
            continue
        try:
            record = json.loads(line)
        except (ValueError, UnicodeError):
            continue
        message = record.get('message') if isinstance(record, dict) else None
        if not isinstance(message, dict):
            continue
        content = message.get('content')
        if record.get('type') == 'user':
            if isinstance(content, list) and any(isinstance(b, dict) and b.get('type') == 'tool_result' for b in content):
                results.update(b.get('tool_use_id') for b in content if isinstance(b, dict))
            elif not record.get('isMeta') and content:
                return f'“{said}”' if said else 'thinking'  # a prompt after the last reply
            continue
        if not isinstance(content, list):
            continue
        if record.get('type') != 'assistant':
            continue
        if message.get('stop_reason') == 'end_turn':
            return None
        # Claude Code writes each block of a reply as its own record: a thinking-only record
        # usually precedes the next tool call, so look past it to the last step.
        for block in reversed(content):
            if not isinstance(block, dict):
                continue
            if block.get('type') == 'tool_use':
                step = clean(f"{'after' if block.get('id') in results else '▸'} {tool_step(block)}")
                return f'“{said}” · {step}' if said else step
            if block.get('type') == 'text' and said is None and clean(block.get('text') or ''):
                said = clean(block['text'].strip().splitlines()[0])
    return f'“{said}”' if said else 'thinking'


def tool_step(block):
    """'Tool what': the description a call gives itself (what Claude Code shows), then the command."""
    args = block.get('input') if isinstance(block.get('input'), dict) else {}
    arg = next((args[k] for k in TOOL_ARGS if isinstance(args.get(k), str) and args[k].strip()), '')
    command = args.get('command')
    if isinstance(command, str) and command.strip() and command != arg:
        arg += ' — ' + command
    return f"{block.get('name', '?')} {arg}"


def background_shells(root, sid):
    """Background shell commands of a session and its subagents without a completion notice yet."""
    started, ended, task_of = {}, set(), {}
    logs = [*(root / 'projects').glob('*/' + sid + '.jsonl'), *(root / 'projects').glob('*/' + sid + '/subagents/*.jsonl')]
    for log in logs:
        try:
            data = log.read_bytes()  # ponytail: whole files, a launch can be hours back; fine at a few MB
        except OSError:
            continue
        # A task ends with a notification (completed, failed) or a TaskStop, which sends none.
        ended.update(re.findall(rb'<tool-use-id>(\w+)</tool-use-id>', data))
        ended.update(re.findall(rb'<task-id>(\w+)</task-id>', data))
        ended.update(re.findall(rb'stopped task: (\w+)', data))
        for line in data.splitlines():
            if b'"run_in_background":true' not in line and b'running in background with ID' not in line:
                continue
            try:
                record = json.loads(line)
                blocks = record['message']['content']
            except (ValueError, UnicodeError, KeyError, TypeError):
                continue
            for b in blocks if isinstance(blocks, list) else []:
                if isinstance(b, dict) and b.get('type') == 'tool_result':
                    m = re.search(r'running in background with ID: (\w+)', str(b.get('content')))
                    if m:
                        task_of[str(b.get('tool_use_id')).encode()] = m[1].encode()
                    continue
                args = b.get('input') if isinstance(b, dict) else None
                if b.get('type') == 'tool_use' and b.get('name') == 'Bash' and isinstance(args, dict) and args.get('run_in_background') is True:
                    what = args.get('command') or args.get('description') or 'Bash'
                    started[str(b.get('id')).encode()] = (str(record.get('timestamp') or ''), clean(what))
    return [what for i, (_, what) in sorted(started.items(), key=lambda kv: kv[1][0])
            if i not in ended and task_of.get(i) not in ended]


def subagents(root, sid, max_age=600):
    """Running subagents of a session: (type, description, latest tool call)."""
    out = []
    now = time.time()
    for meta_path in sorted((root / 'projects').glob('*/' + sid + '/subagents/*.meta.json')):
        meta = read_json(meta_path) or {}
        if meta.get('finished'):
            continue
        log = meta_path.with_name(meta_path.name[:-len('.meta.json')] + '.jsonl')
        try:
            if now - log.stat().st_mtime > max_age:
                continue  # ponytail: older versions lack 'finished'; no writes for 10 min = finished or killed
        except OSError:
            continue
        action = last_action(log)
        if action is None:
            continue
        out.append((clean(meta.get('agentType') or 'agent'), clean(meta.get('description') or ''), action))
    return out


def active_tasks(root, session):
    tasks = task_files(root, session)
    if not tasks:
        tasks = transcript_todos(root, session)
    descriptions = []
    for task in tasks:
        if str(task.get('status', '')).replace('-', '_').casefold() not in ('in_progress', 'running', 'active'):
            continue
        description = task.get('activeForm') or task.get('subject') or task.get('content') or task.get('description')
        if isinstance(description, str) and clean(description):
            descriptions.append(clean(description))
    return list(dict.fromkeys(descriptions))


def claude_rows(roots, local_root, keys, max_tasks):
    """Return issue-linked lines, unlinked session groups and a status summary."""
    linked = collections.defaultdict(list)
    unlinked = []
    counts = collections.Counter()
    seen = set()
    live = live_processes()
    for root in roots:
        for path in sorted((root / 'sessions').glob('*.json')):
            s = read_json(path)
            if not isinstance(s, dict):
                continue
            sid = s.get('sessionId') or s.get('session_id')
            if not safe_id(sid):
                continue
            # The PID namespace, pid and start time in the file match a process on this host, the
            # devcontainers' included; a file without them falls back to a pid probe, local only.
            alive = session_alive(s, live)
            if alive is False:
                continue
            if alive is None and root == local_root:
                pid = s.get('pid')
                if not isinstance(pid, int) and path.stem.isdigit():
                    pid = int(path.stem)
                if not pid_alive(pid):
                    continue
            identity = (root, sid)
            if identity in seen:
                continue
            seen.add(identity)
            name = clean(s.get('name') or s.get('title') or '')
            status = str(s.get('status') or s.get('state') or '').casefold()
            if status in ('waiting', 'blocked', 'needs_input'):
                icon, code, label = '!', 31, 'waiting'
            elif status in ('busy', 'working', 'running'):
                icon, code, label = '◉', 36, 'working'
            # 'shell' is a session at its prompt (a bg job waiting for its first prompt, a session after
            # /clear), not a running command; background shells show under a working session.
            elif status in ('idle', 'done', 'completed', 'shell'):
                icon, code, label = '◇', 90, 'idle'
            elif status in ('failed', 'stopped'):
                icon, code, label = '!', 31, status
            else:
                icon, code, label = '?', 90, 'state unknown'
            descriptions = active_tasks(root, s)
            agents = subagents(root, sid)
            action = None
            if label in ('working', 'waiting'):
                log = next((root / 'projects').glob('*/' + sid + '.jsonl'), None)
                action = last_action(log) if log else None
            shells = background_shells(root, sid) if label in ('working', 'waiting') else []
            # Hide sessions that are idle and have no unfinished active step or running subagent.
            if label == 'idle' and not descriptions and not agents:
                continue
            counts[label] += 1
            cwd = clean(s.get('cwd') or '')
            # Link only unambiguous references in the session name.
            key = link(name, keys, cwd)
            short = Path(cwd).name if cwd else sid[:8]
            shown = []
            for desc in descriptions[:max_tasks]:
                prefix = '' if label == 'working' else label + ' · '
                shown.append((f'  ↳ {icon} {prefix}{unref(desc, key)}', code))
            if len(descriptions) > max_tasks:
                shown.append((f'  ↳ … {len(descriptions) - max_tasks} more active', 90))
            # A subagent whose title names one board issue goes under that issue instead.
            here = []
            for kind, desc, step in agents:
                akey = link(desc, keys, cwd)
                if akey in keys and akey != key:
                    linked[akey] += [(f'  ↳ \U000f167a {unref(desc, akey)} · {short}', 36), (f'      {step}', 90)]
                else:
                    here.append((kind, desc, step))
            # A background Agent launch: the subagent's own line says it already.
            if action in {f'after Agent {desc}' for _, desc, _ in agents}:
                action = None
            agents = here
            if action:
                shown.append((f'  ↳ {action}', 36 if action.startswith('▸') else 90))
            for cmd in shells[-max_tasks:]:
                shown.append((f'  ↳ ⧗ bg {cmd}', 90))
            if len(shells) > max_tasks:
                shown.append((f'  ↳ … {len(shells) - max_tasks} more background shells', 90))
            for kind, desc, step in agents[:max_tasks]:
                shown.append((f'  ↳ \U000f167a {unref(desc, key) or kind}', 36))
                shown.append((f'      {step}', 90))
            if len(agents) > max_tasks:
                shown.append((f'  ↳ \U000f167a … {len(agents) - max_tasks} more subagents', 90))
            reason = clean(s.get('waitingFor') or '') if label == 'waiting' else ''
            # Unlinked sessions have their name and state in the header already.
            if (key is not None or reason) and not descriptions and not agents:
                detail = reason or name or short
                if key is not None and detail == name:
                    detail = short
                shown.insert(0, (f'  ↳ {icon} {label} · {detail}', code))
            if key is not None:
                linked[key].extend(shown)
            else:
                # Separate section, not attached to an unrelated GitHub issue.
                # The working directory names the project; session names are often generic.
                header = f'{icon} {Path(cwd).name if cwd else name or short} · {label}'
                unlinked.append([(header, code), *shown] if shown else [(header, code)])
    return linked, unlinked, counts


class Resized(Exception):
    pass


SLEEPING = [False]
MTIME = os.stat(__file__).st_mtime


def on_resize(*_):
    # Only interrupt the sleep; a resize during drawing is picked up by the next one.
    if SLEEPING[0]:
        raise Resized


def render(lines, header, summary, hidden, error, tty, colour):
    cols, height = shutil.get_terminal_size((80, 24))
    width = max(1, cols - 1)
    room = max(0, height - 3 - bool(error)) if tty else len(lines)
    hidden = list(hidden)
    if len(lines) > room:
        hidden.append(f'{len(lines) - room} lines below pane')
    if tty:
        sys.stdout.write('\033[H\033[2J')
    def line(s, code=0):
        s = clip(s, width)
        print(f'\033[{code}m{s}\033[0m' if colour and code else s)
    line(header, 90)
    for text, code in lines[:room]:
        line(text, code)
    line(summary, 90)
    line(' · '.join(hidden) or 'All items shown', 90)
    if error:
        line(error, 31)
    sys.stdout.flush()


@functools.lru_cache(maxsize=None)  # ponytail: never re-read; a changed remote needs a restart
def remote_repos(base):
    """owner/repo (casefolded) of the GitHub origin remotes in base and its direct subfolders."""
    base = Path(base)
    def is_repo(d):
        try:
            return (d / '.git').exists()
        except OSError:
            return False  # unreadable folder
    try:
        subdirs = sorted(filter(is_repo, base.iterdir()))
    except OSError:
        subdirs = []
    repos = []
    for d in [base, *subdirs]:
        try:
            url = subprocess.run(['git', '-C', str(d), 'remote', 'get-url', 'origin'],
                                 capture_output=True, text=True, timeout=5).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            continue
        m = re.match(r'(?:https?://|ssh://)?(?:[^@/]+@)?github\.com[:/]([\w.-]+/[\w.-]+?)(?:\.git)?/?$', url, re.I)
        if m and m[1].casefold() not in repos:
            repos.append(m[1].casefold())  # GitHub names ignore case.
    return tuple(repos)


BOARD_QUERY = """
query($owner: String!, $number: Int!, $first: Int!, $after: String) {
  repositoryOwner(login: $owner) { ... on ProjectV2Owner { projectV2(number: $number) {
    items(first: $first, after: $after) {
      totalCount
      pageInfo { hasNextPage endCursor }
      nodes {
        status: fieldValueByName(name: "Status") { ... on ProjectV2ItemFieldSingleSelectValue { name } }
        content {
          ... on Issue { number title repository { nameWithOwner } }
          ... on PullRequest { number title repository { nameWithOwner } }
          ... on DraftIssue { title }
        }
      }
    }
  } } }
  rateLimit { cost remaining }
}"""


def fetch_board(owner, number, limit):
    """The board's items with only what the pane shows. 'gh project item-list' asks for every
    field of every item, which GitHub prices at about 100 points a fetch; this costs about 1."""
    items, after, total = [], None, 0
    while len(items) < limit:
        cmd = ['gh', 'api', 'graphql', '-f', 'query=' + BOARD_QUERY, '-f', 'owner=' + owner,
               '-F', f'number={number}', '-F', f'first={min(100, limit - len(items))}']
        if after:
            cmd += ['-f', 'after=' + after]
        r = subprocess.run(cmd, capture_output=True, text=True, check=True, timeout=45)
        reply = json.loads(r.stdout)
        page = (((reply.get('data') or {}).get('repositoryOwner') or {}).get('projectV2') or {}).get('items')
        if not isinstance(page, dict):
            raise ValueError(f'project {number} of {owner} not found')
        total = page.get('totalCount') or 0
        for node in page.get('nodes') or []:
            c = (node or {}).get('content') or {}
            items.append({'status': ((node or {}).get('status') or {}).get('name') or '',
                          'title': c.get('title') or '',
                          'content': {'number': c.get('number'), 'title': c.get('title'),
                                      'repository': (c.get('repository') or {}).get('nameWithOwner')}})
        info = page.get('pageInfo') or {}
        if not info.get('hasNextPage'):
            break
        after = info.get('endCursor')
    return {'items': items, 'totalCount': total}


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('owner', nargs='?', help='User or org; default: from the origin remotes here and in subfolders')
    p.add_argument('project', type=int)
    p.add_argument('--interval', type=float, default=300, help='Seconds between board fetches from GitHub (default 300); 0 = once')
    p.add_argument('--limit', type=int, default=500)
    p.add_argument('--show-backlog', action='store_true')
    p.add_argument('--hide-done', action='store_true')
    p.add_argument('--max-done', type=int, metavar='N', help='Show at most N done tickets, in board order')
    p.add_argument('--repo', action='store_true', help='Show whole repository names with issue numbers (default: a short unique prefix)')
    p.add_argument('--claude-dir', action='append', type=Path, metavar='PATH',
                   help='Additional mounted Claude config directory; repeat for multiple containers '
                        '(default: the nearest .claude-devcontainer here or above)')
    p.add_argument('--claude-interval', type=float, default=2, help='Seconds between Claude updates (default 2)')
    p.add_argument('--no-claude', action='store_true', help='Disable Claude monitoring')
    p.add_argument('--claude-steps', type=int, default=2, help='Max active task lines per session (default 2)')
    a = p.parse_args()
    if not a.owner:
        owners = list(dict.fromkeys(r.split('/')[0] for r in remote_repos(str(Path.cwd()))))
        if len(owners) != 1:
            p.error('give the owner: ' + (f'remotes name {", ".join(owners)}' if owners else 'no GitHub origin remote here or in subfolders'))
        a.owner = owners[0]
    if a.hide_done:
        a.max_done = 0
    if a.interval < 0 or a.limit < 1 or (a.max_done or 0) < 0 or a.claude_steps < 1 or a.claude_interval <= 0:
        p.error('interval and max-done must be non-negative; limit, claude-steps and claude-interval must be positive')
    local_root = Path(os.environ.get('CLAUDE_CONFIG_DIR') or '~/.claude').expanduser().resolve()
    extra = a.claude_dir or []
    if not extra:
        # A dcc project keeps its container's Claude config in .claude-devcontainer at its root.
        here = Path.cwd()
        extra = [d for d in (x / '.claude-devcontainer' for x in (here, *here.parents)) if (d / 'sessions').is_dir()][:1]
    roots = list(dict.fromkeys([local_root, *(x.expanduser().resolve() for x in extra)]))
    tty = sys.stdout.isatty()
    colour = tty and 'NO_COLOR' not in os.environ and os.environ.get('TERM') != 'dumb'
    data = None
    if tty and hasattr(signal, 'SIGWINCH'):
        signal.signal(signal.SIGWINCH, on_resize)
    # The last good board, kept on disk: a restart within --interval shows it without a fetch.
    cache = Path(os.environ.get('XDG_CACHE_HOME') or '~/.cache').expanduser() / f'gh-project-status-{a.owner}-{a.project}.json'
    next_fetch, error, failures = 0, '', 0
    try:
        age = time.time() - cache.stat().st_mtime
        if age < a.interval:
            data = read_json(cache)
            if isinstance(data, dict) and isinstance(data.get('items'), list):
                next_fetch = time.monotonic() + a.interval - age
            else:
                data = None
    except OSError:
        pass
    while True:
        # The board comes from GitHub every --interval; the Claude lines are local files, read more often.
        if time.monotonic() >= next_fetch:
            error = ''
            try:
                data, failures = fetch_board(a.owner, a.project, a.limit), 0
                try:
                    cache.parent.mkdir(parents=True, exist_ok=True)
                    tmp = cache.with_suffix('.tmp')
                    tmp.write_text(json.dumps(data), encoding='utf-8')
                    tmp.replace(cache)
                except OSError:
                    pass  # no cache, only a fetch more after a restart
            except (OSError, ValueError, subprocess.SubprocessError) as e:
                error = (getattr(e, 'stderr', '') or str(e)).strip()
                failures += 1
            # After a failure (a rate limit, most often) wait twice as long each time, at most 15 min.
            delay = a.interval if not failures else min(a.interval * 2 ** failures, max(a.interval, 900))
            next_fetch = time.monotonic() + delay
            if error and a.interval:
                error += f' · next try in {int(delay)} s'
        rows, counts = [], collections.Counter()
        items = (data or {}).get('items', [])
        visible_keys = set()
        repo_of = lambda item: repo_name((item.get('content') or {}).get('repository') or item.get('repository')).split('/')[-1]
        short = abbreviations(filter(None, map(repo_of, items)))
        for item in items:
            status = str(item.get('status') or 'No status').strip()
            rank = ALIASES.get(status.casefold(), 4)
            _, icon, code, group = STATES[rank]
            counts[group] += 1
            if group == 'backlog' and not a.show_backlog:
                continue
            if group == 'done' and a.max_done is not None and counts['done'] > a.max_done:
                continue
            c = item.get('content') or {}
            repo = repo_of(item)
            number = ('#' + str(c['number']) + ' ') if c.get('number') else ''
            if repo and number:
                number = (repo if a.repo else short[repo]) + number
            title = item.get('title') or c.get('title') or '(untitled)'
            label = f'[{status}] ' if group == 'other' else ''
            key = issue_key(item)
            if key:
                visible_keys.add(key)
            rows.append((rank, f'{icon} {number}{label}{title}', code, key))
        linked, unlinked, cc = ({}, [], {}) if a.no_claude else claude_rows(roots, local_root, visible_keys, a.claude_steps)
        rows.sort(key=lambda row: row[0])
        # Unlinked sessions first, then the board: its open tickets, then the done (and backlog) ones.
        project = f'PROJECT {a.owner} #{a.project}'
        lines = []
        if unlinked:
            for group in unlinked:
                lines.extend(group)
            lines += [('', 0), (project, 90)]
        for rank, text, code, key in rows:
            lines.append((text, code))
            lines.extend(linked.get(key, []))
        header = f'{"CLAUDE · UNLINKED" if unlinked else project} · {time.strftime("%H:%M:%S")}'
        summary = f'{counts["active"]} active · {counts["blocked"]} blocked · {counts["done"]} done'
        if cc:
            summary += f' · CC {cc.get("working", 0)} busy/{cc.get("waiting", 0)} wait'
        hidden = []
        if not a.show_backlog:
            hidden.append(f'{counts["backlog"]} backlog hidden')
        if a.max_done is not None and counts['done'] > a.max_done:
            hidden.append(f'{counts["done"] - a.max_done} done hidden')
        total = (data or {}).get('totalCount', len(items))
        if isinstance(total, int) and total > len(items):
            hidden.append(f'{total - len(items)} not fetched; raise --limit')
        if error:
            header += ' · STALE' if data is not None else ' · ERROR'
        render(lines, header, summary, hidden, error, tty, colour)
        if a.interval == 0 or not tty:
            return int(bool(error))
        # Sleep until the next update; a window resize redraws the same data at the new size.
        # A changed script restarts itself, so a pane that keeps running picks up a new version.
        try:
            if os.stat(__file__).st_mtime != MTIME:
                os.execv(sys.executable, [sys.executable, *sys.argv])
        except OSError:
            pass
        deadline = time.monotonic() + (a.interval if a.no_claude else min(a.interval, a.claude_interval))
        while (left := deadline - time.monotonic()) > 0:
            try:
                SLEEPING[0] = True
                time.sleep(left)
            except Resized:
                render(lines, header, summary, hidden, error, tty, colour)
            finally:
                SLEEPING[0] = False


if __name__ == '__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
