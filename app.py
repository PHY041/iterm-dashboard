#!/usr/bin/env python3
"""
iTerm Session Dashboard - Web 管理界面
"""

from flask import Flask, render_template, jsonify, request
from flask_cors import CORS
import subprocess
import json
from pathlib import Path
from datetime import datetime, timezone
import re

app = Flask(__name__)
CORS(app)

CLAUDE_DIR = Path.home() / ".claude"
DATA_FILE = Path.home() / ".iterm-sessions.json"
SESSIONS_INDEX_FILE = CLAUDE_DIR / "projects" / "-Users-haoyangpang" / "sessions-index.json"

_sessions_cache = {"data": None, "time": 0}
CACHE_TTL = 30  # 30 秒缓存

TOOL_LABELS = {
    "Read": ("读取", "📖"),
    "Write": ("写入", "✏️"),
    "Edit": ("编辑", "🔧"),
    "MultiEdit": ("多处编辑", "🔧"),
    "Bash": ("执行", "⚡"),
    "Glob": ("搜索文件", "🔍"),
    "Grep": ("搜索内容", "🔍"),
    "WebSearch": ("网络搜索", "🌐"),
    "WebFetch": ("抓取网页", "🌐"),
    "Agent": ("子任务", "🤖"),
    "Skill": ("技能", "🎯"),
    "TodoWrite": ("更新 Todo", "📋"),
    "TaskCreate": ("创建任务", "📋"),
    "TaskUpdate": ("更新任务", "📋"),
}

WRITE_TOOLS = {"Write", "Edit", "MultiEdit"}
READ_TOOLS = {"Read", "Glob", "Grep"}
EXEC_TOOLS = {"Bash"}

# 从路径中过滤掉的通用目录名
_GENERIC_DIRS = {"Desktop", "Documents", "Downloads", "code", "projects", "src", "vibe projects", "Canlah+Marketing"}


def auto_title(entry: dict) -> str:
    """从 session 数据自动生成简短标题：项目名 · 用户意图"""
    # 1. 提取项目名
    project = _extract_project_name(entry)

    # 2. 提取用户意图（从 firstPrompt 或扫描更多消息）
    intent = _extract_intent(entry)

    # 跳过明显的垃圾数据
    if intent and re.match(r'^[a-z0-9]{30,}', intent):
        intent = ""

    if project and intent:
        return f"{project} · {intent}"
    elif intent:
        return intent
    elif project:
        return project
    return ""


def _extract_project_name(entry: dict) -> str:
    """从 cwd/projectPath 提取简洁的项目名"""
    cwd = entry.get("cwd") or entry.get("projectPath") or ""
    if not cwd or cwd == str(Path.home()):
        return ""
    parts = Path(cwd).parts
    home_parts = Path.home().parts
    meaningful = [p for p in parts if p not in home_parts and p not in _GENERIC_DIRS]
    if meaningful:
        return meaningful[-1]
    return ""


def _clean_prompt(text: str) -> str:
    """清理 prompt 文本，去掉常见模板前缀，提取核心意图"""
    text = text.strip()
    # 去掉 "Implement the following plan:" 等模板前缀
    text = re.sub(r'^Implement the following plan:\s*', '', text, flags=re.IGNORECASE)
    text = re.sub(r'^Please implement:?\s*', '', text, flags=re.IGNORECASE)
    text = re.sub(r'^Continue with:?\s*', '', text, flags=re.IGNORECASE)
    # 去掉 markdown 标题符号
    text = re.sub(r'^#+\s*', '', text)
    # 去掉中文客气前缀
    text = re.sub(r'^(帮我|请你?|你能|可以|能不能|咱们|我们|你)\s*', '', text)
    # 去掉 "看看/看下/看一下" 等
    text = re.sub(r'^(看看|看下|看一下)\s*', '', text)
    # 去掉 "Plan:" 前缀
    text = re.sub(r'^Plan:\s*', '', text, flags=re.IGNORECASE)
    # 截取到第一个换行或 "##" 之前
    text = text.split('\n')[0].split('##')[0].strip()
    # 去掉尾部的 " —" 或 " -" 后的不完整内容
    text = re.sub(r'\s*[—–-]\s*$', '', text)
    return text.strip()


def _extract_intent(entry: dict) -> str:
    """从 session 内容提取用户意图摘要"""
    # 优先用 summary（Claude 自己生成的摘要）
    summary = entry.get("summary", "")
    if summary and len(summary) > 5:
        return _clean_prompt(summary)[:45]

    # 其次用 firstPrompt
    prompt = entry.get("firstPrompt", "")
    if prompt and len(prompt) > 3:
        cleaned = _clean_prompt(prompt)
        if len(cleaned) > 3:
            return cleaned[:45]

    # 最后尝试从 .jsonl 扫描更多用户消息
    full_path = Path(entry.get("fullPath", ""))
    if not full_path.exists():
        return ""

    user_msgs = []
    try:
        with open(full_path, "r") as f:
            for i, line in enumerate(f):
                if i > 200:
                    break
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if d.get("type") != "user":
                    continue
                content = d.get("message", {}).get("content", [])
                if isinstance(content, list):
                    for c in content:
                        if isinstance(c, dict) and c.get("type") == "text":
                            t = c.get("text", "").strip()
                            if t and len(t) > 5 and not t.startswith(("{", "[", "<", "```")):
                                user_msgs.append(t[:100])
                                break
                elif isinstance(content, str) and len(content) > 5:
                    if not content.startswith(("{", "[", "<")):
                        user_msgs.append(content[:100])
                if len(user_msgs) >= 3:
                    break
    except Exception:
        pass

    if user_msgs:
        best = max(user_msgs, key=len)
        return _clean_prompt(best)[:45]

    return ""


def load_sessions_index():
    """加载所有 Claude Code session 索引（带 30s 缓存）"""
    import time as _time
    now = _time.time()
    if _sessions_cache["data"] is not None and now - _sessions_cache["time"] < CACHE_TTL:
        return _sessions_cache["data"]
    result = _load_sessions_index_impl()
    _sessions_cache["data"] = result
    _sessions_cache["time"] = now
    return result


def _load_sessions_index_impl():
    """加载所有 Claude Code session 索引，合并 sessions-index.json 和直接扫描 .jsonl 文件"""
    entries_by_id = {}

    # 1. 从所有 sessions-index.json 加载（可能过时但有 summary 等元数据）
    projects_dir = CLAUDE_DIR / "projects"
    if projects_dir.exists():
        for idx_file in projects_dir.rglob("sessions-index.json"):
            try:
                data = json.loads(idx_file.read_text())
                for entry in data.get("entries", []):
                    sid = entry.get("sessionId")
                    if sid:
                        entries_by_id[sid] = entry
            except Exception:
                continue

    # 2. 直接扫描 .jsonl 文件补全缺失的 session（解决 index 过时问题）
    for proj_dir in projects_dir.iterdir():
        if not proj_dir.is_dir():
            continue
        for jsonl_file in proj_dir.glob("*.jsonl"):
            sid = jsonl_file.stem
            # 跳过 subagent 文件（名字以 agent- 开头）
            if sid.startswith("agent-"):
                continue

            stat = jsonl_file.stat()
            file_mtime = datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).isoformat()

            if sid in entries_by_id:
                # 更新 fullPath 和 modified（文件可能比 index 新）
                existing = entries_by_id[sid]
                existing["fullPath"] = str(jsonl_file)
                if file_mtime > existing.get("modified", ""):
                    existing["modified"] = file_mtime
                continue

            # 新 session：从 .jsonl 提取基本信息
            first_prompt = ""
            summary = ""
            project_path = ""
            msg_count = 0
            created = ""
            try:
                with open(jsonl_file, "r") as f:
                    for line_num, line in enumerate(f):
                        if line_num > 100:
                            break  # 只读前 100 行获取基本信息
                        try:
                            d = json.loads(line)
                        except json.JSONDecodeError:
                            continue

                        if not created and d.get("timestamp"):
                            created = d["timestamp"]

                        if d.get("type") == "user":
                            msg_count += 1
                            if not first_prompt:
                                content = d.get("message", {}).get("content", [])
                                if isinstance(content, list):
                                    for c in content:
                                        if isinstance(c, dict) and c.get("type") == "text":
                                            t = c.get("text", "")[:100]
                                            if t and not t.startswith("{") and not t.startswith("[") and not t.startswith("<"):
                                                first_prompt = t
                                                break
                                elif isinstance(content, str) and not content.startswith(("<", "{", "[")):
                                    first_prompt = content[:100]

                        if d.get("type") == "assistant":
                            msg_count += 1

                        if d.get("type") == "summary":
                            s = d.get("data", {})
                            summary = s.get("title") or s.get("summary") or summary

                        if d.get("cwd") and not project_path:
                            project_path = d["cwd"]
            except Exception:
                continue

            # 尝试从目录名推断 projectPath
            if not project_path:
                dir_name = proj_dir.name
                if dir_name.startswith("-"):
                    project_path = dir_name.replace("-", "/")

            entries_by_id[sid] = {
                "sessionId": sid,
                "fullPath": str(jsonl_file),
                "summary": summary,
                "firstPrompt": first_prompt,
                "messageCount": msg_count,
                "created": created,
                "modified": file_mtime,
                "projectPath": project_path,
                "gitBranch": "",
            }

    # 从 .jsonl 最后几行补全 cwd 信息
    for sid, entry in entries_by_id.items():
        if entry.get("cwd"):
            continue
        full_path = Path(entry.get("fullPath", ""))
        if not full_path.exists():
            continue
        try:
            with open(full_path, "rb") as f:
                f.seek(0, 2)
                size = f.tell()
                f.seek(max(0, size - 3000))
                chunk = f.read().decode("utf-8", errors="ignore")
                for line in reversed(chunk.strip().split("\n")):
                    try:
                        d = json.loads(line)
                        if d.get("cwd"):
                            entry["cwd"] = d["cwd"]
                            if not entry.get("projectPath") or entry["projectPath"] == str(Path.home()):
                                entry["projectPath"] = d["cwd"]
                            break
                    except json.JSONDecodeError:
                        continue
        except Exception:
            continue

    entries = list(entries_by_id.values())
    entries.sort(key=lambda x: x.get("modified", ""), reverse=True)
    return entries


def get_relative_time(iso_time_str):
    """将 ISO 时间转换为相对时间（如 '5分钟前'）"""
    if not iso_time_str:
        return None
    try:
        # 解析 ISO 时间
        dt = datetime.fromisoformat(iso_time_str.replace('Z', '+00:00'))
        now = datetime.now(timezone.utc)
        diff = now - dt

        seconds = diff.total_seconds()
        if seconds < 60:
            return "刚刚"
        elif seconds < 3600:
            minutes = int(seconds / 60)
            return f"{minutes}分钟前"
        elif seconds < 86400:
            hours = int(seconds / 3600)
            return f"{hours}小时前"
        elif seconds < 604800:
            days = int(seconds / 86400)
            return f"{days}天前"
        else:
            weeks = int(seconds / 604800)
            return f"{weeks}周前"
    except Exception:
        return None


def match_session_to_claude(iterm_name, sessions_index):
    """
    将 iTerm session 名称匹配到 Claude Code session
    返回匹配到的 session entry 或 None
    """
    clean_name = extract_session_id_from_name(iterm_name).lower().strip()
    if not clean_name or clean_name == "claude code":
        return None

    # 1. 精确匹配 customTitle
    for entry in sessions_index:
        custom_title = entry.get("customTitle", "").lower()
        if custom_title and clean_name == custom_title:
            return entry

    # 2. 模糊匹配 summary、customTitle、firstPrompt
    for entry in sessions_index:
        summary = entry.get("summary", "").lower()
        custom_title = entry.get("customTitle", "").lower()
        first_prompt = entry.get("firstPrompt", "").lower()

        if len(clean_name) > 3:
            if clean_name in summary or clean_name in custom_title:
                return entry
            if clean_name in first_prompt:
                return entry

    # 3. 匹配关键词（cwd + projectPath + firstPrompt + summary）
    _stop_words = {"the", "and", "for", "with", "this", "that", "from", "app", "code", "node", "ssh", "session"}
    name_words = [w for w in clean_name.replace("-", " ").replace("_", " ").split()
                  if len(w) > 2 and w not in _stop_words]
    if name_words:
        best = None
        best_score = 0
        for entry in sessions_index:
            cwd = entry.get("cwd", "").lower()
            project_path = entry.get("projectPath", "").lower()
            first_prompt = entry.get("firstPrompt", "").lower()
            summary_text = entry.get("summary", "").lower()
            search_text = f"{cwd} {project_path} {first_prompt} {summary_text}"
            score = sum(1 for w in name_words if w in search_text)
            if score > best_score:
                best_score = score
                best = entry
        # 要求至少匹配一定数量的关键词
        min_score = max(1, len(name_words) // 2)
        if best and best_score >= min_score:
            return best

    return None


def shorten_path(path):
    """缩短路径显示，用 ~ 替换 home 目录"""
    if not path:
        return ""
    home = str(Path.home())
    if path.startswith(home):
        return "~" + path[len(home):]
    return path

def get_claude_pid_from_tty(tty: str) -> int | None:
    """通过 TTY 找到 claude 进程 PID"""
    try:
        tty_short = tty.replace("/dev/", "")
        result = subprocess.run(
            ["ps", "-t", tty_short, "-o", "pid=,comm="],
            capture_output=True, text=True, timeout=3
        )
        if result.returncode != 0 or not result.stdout.strip():
            return None

        for line in result.stdout.strip().splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) == 2 and parts[1].strip() == "claude":
                return int(parts[0])
    except Exception:
        pass
    return None


def get_cwd_from_tty(tty: str) -> str | None:
    """通过 TTY 找到进程的工作目录"""
    try:
        tty_short = tty.replace("/dev/", "")
        result = subprocess.run(
            ["ps", "-t", tty_short, "-o", "pid=,comm="],
            capture_output=True, text=True, timeout=3
        )
        if result.returncode != 0 or not result.stdout.strip():
            return None

        pids = []
        for line in result.stdout.strip().splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) == 2:
                pids.append((int(parts[0]), parts[1].strip()))

        pids.sort(key=lambda x: x[0], reverse=True)
        target_pid = None
        for pid, comm in pids:
            if "claude" in comm.lower() or "node" in comm.lower():
                target_pid = pid
                break
        if not target_pid:
            for pid, comm in pids:
                if comm not in ("zsh", "bash", "sh", "fish", "login", "ps"):
                    target_pid = pid
                    break
        if not target_pid and pids:
            target_pid = pids[0][0]

        if not target_pid:
            return None

        lsof_result = subprocess.run(
            ["lsof", "-p", str(target_pid), "-a", "-d", "cwd", "-Fn"],
            capture_output=True, text=True, timeout=3
        )
        for line in lsof_result.stdout.splitlines():
            if line.startswith("n"):
                return line[1:]
    except Exception as e:
        print(f"get_cwd_from_tty error: {e}")
    return None


def match_session_by_pid(tty: str, sessions_index: list[dict]) -> dict | None:
    """通过 claude 进程启动时间匹配到 session"""
    claude_pid = get_claude_pid_from_tty(tty)
    if not claude_pid:
        return None

    try:
        # 获取进程启动时间
        result = subprocess.run(
            ["ps", "-p", str(claude_pid), "-o", "lstart="],
            capture_output=True, text=True, timeout=3
        )
        if result.returncode != 0 or not result.stdout.strip():
            return None

        proc_start = datetime.strptime(result.stdout.strip(), "%a %d %b %H:%M:%S %Y")
        proc_start = proc_start.replace(tzinfo=timezone.utc)

        # 找到在进程启动前后 10 分钟内创建的 session，取最近修改的
        best = None
        best_diff = float("inf")
        for entry in sessions_index:
            created = entry.get("created", "")
            if not created:
                continue
            try:
                session_created = datetime.fromisoformat(created.replace("Z", "+00:00"))
                diff = abs((proc_start - session_created).total_seconds())
                if diff < 600 and diff < best_diff:  # 10 分钟窗口
                    best_diff = diff
                    best = entry
            except Exception:
                continue

        return best
    except Exception:
        return None


def match_session_by_cwd(cwd: str, sessions_index: list[dict]) -> dict | None:
    """用 CWD 精确匹配 sessions-index 中的 projectPath"""
    if not cwd:
        return None
    cwd = cwd.rstrip("/")
    # home 目录太通用，跳过
    if cwd == str(Path.home()):
        return None

    for entry in sessions_index:
        proj = entry.get("projectPath", "").rstrip("/")
        if proj == cwd:
            return entry

    for entry in sessions_index:
        proj = entry.get("projectPath", "").rstrip("/")
        if proj and cwd.startswith(proj + "/"):
            return entry

    return None


def get_session_card_stats(session_id: str, sessions_index: list) -> dict | None:
    """快速扫描 session .jsonl，计算卡片统计数据"""
    entry = next((e for e in sessions_index if e.get("sessionId") == session_id), None)
    if not entry:
        return None

    full_path = Path(entry.get("fullPath", ""))
    if not full_path.exists():
        return None

    tool_counts: dict[str, int] = {}
    file_counts: dict[str, int] = {}
    last_tool: dict | None = None

    try:
        with open(full_path, "r") as f:
            for line in f:
                try:
                    data = json.loads(line)
                except json.JSONDecodeError:
                    continue

                if data.get("type") != "assistant":
                    continue

                content = data.get("message", {}).get("content", [])
                if not isinstance(content, list):
                    continue

                for c in content:
                    if not isinstance(c, dict) or c.get("type") != "tool_use":
                        continue
                    tool_name = c.get("name", "")
                    if not tool_name:
                        continue

                    tool_counts[tool_name] = tool_counts.get(tool_name, 0) + 1

                    inp = c.get("input", {})
                    target = (inp.get("file_path") or inp.get("path") or
                              inp.get("command", "")[:50] or "")
                    label, icon = TOOL_LABELS.get(tool_name, (tool_name, "🔨"))
                    last_tool = {"tool": tool_name, "target": shorten_path(target), "icon": icon, "label": label}

                    file_path = inp.get("file_path") or inp.get("path", "")
                    if file_path:
                        file_counts[file_path] = file_counts.get(file_path, 0) + 1
    except Exception as e:
        print(f"get_session_card_stats error: {e}")
        return None

    reads = sum(tool_counts.get(t, 0) for t in READ_TOOLS)
    writes = sum(tool_counts.get(t, 0) for t in WRITE_TOOLS)
    execs = sum(tool_counts.get(t, 0) for t in EXEC_TOOLS)

    top_files = sorted(file_counts.items(), key=lambda x: x[1], reverse=True)[:3]
    top_files_display = [shorten_path(f) for f, _ in top_files]

    return {
        "last_tool": last_tool,
        "reads": reads,
        "writes": writes,
        "execs": execs,
        "top_files": top_files_display,
    }


def parse_session_timeline(session_id: str, sessions_index: list) -> list[dict]:
    """解析 session 的 .jsonl 文件，生成操作时间线"""
    entry = next((e for e in sessions_index if e.get("sessionId") == session_id), None)
    if not entry:
        return []

    full_path = Path(entry.get("fullPath", ""))
    if not full_path.exists():
        return []

    events = []

    try:
        with open(full_path, "r") as f:
            for line in f:
                try:
                    data = json.loads(line)
                except json.JSONDecodeError:
                    continue

                ts = data.get("timestamp", "")
                time_display = ts[11:16] if len(ts) >= 16 else ""

                if data.get("type") == "user":
                    content = data.get("message", {}).get("content", [])
                    text = ""
                    if isinstance(content, list):
                        for c in content:
                            if isinstance(c, dict) and c.get("type") == "text":
                                text = c.get("text", "")[:120]
                                break
                    elif isinstance(content, str):
                        text = content[:120]

                    if text and not text.startswith("{"):
                        events.append({
                            "type": "user_message",
                            "timestamp": ts,
                            "time_display": time_display,
                            "text": text,
                        })

                elif data.get("type") == "assistant":
                    content = data.get("message", {}).get("content", [])
                    if not isinstance(content, list):
                        continue
                    for c in content:
                        if not isinstance(c, dict) or c.get("type") != "tool_use":
                            continue
                        tool_name = c.get("name", "")
                        inp = c.get("input", {})

                        target = (
                            inp.get("file_path") or
                            inp.get("path") or
                            inp.get("command", "")[:80] or
                            inp.get("query", "")[:80] or
                            ""
                        )
                        target = shorten_path(target)

                        label, icon = TOOL_LABELS.get(tool_name, (tool_name, "🔨"))
                        events.append({
                            "type": "tool_use",
                            "tool": tool_name,
                            "timestamp": ts,
                            "time_display": time_display,
                            "target": target,
                            "label": label,
                            "icon": icon,
                        })
    except Exception as e:
        print(f"parse_session_timeline error: {e}")

    events.reverse()
    return events


def get_iterm_sessions():
    """获取当前所有 iTerm session"""
    script = '''
    tell application "iTerm2"
        set output to "["
        set first_item to true
        repeat with w in windows
            repeat with t in tabs of w
                repeat with s in sessions of t
                    if not first_item then
                        set output to output & ","
                    end if
                    set first_item to false
                    set output to output & "{\\"id\\": \\"" & (id of s) & "\\", "
                    set output to output & "\\"name\\": \\"" & (name of s) & "\\", "
                    set output to output & "\\"tty\\": \\"" & (tty of s) & "\\", "
                    set output to output & "\\"window_id\\": " & (id of w) & "}"
                end repeat
            end repeat
        end repeat
        set output to output & "]"
        return output
    end tell
    '''
    result = subprocess.run(['osascript', '-e', script], capture_output=True, text=True)
    if result.returncode != 0:
        return []
    try:
        return json.loads(result.stdout.strip())
    except:
        return []

def extract_session_id_from_name(name):
    """从 iTerm session name 提取信息"""
    # 名字格式通常是 "✳ Session Name (node)" 或类似
    clean_name = re.sub(r'^[⠐⠂✳⠄⠆⠇⠈⠉⠊⠋⠌⠍⠎⠏⠑⠒⠓⠔⠕⠖⠗⠘⠙⠚⠛⠜⠝⠞⠟⠠⠡⠢⠣⠤⠥⠦⠧⠨⠩⠪⠫⠬⠭⠮⠯⠰⠱⠲⠳⠴⠵⠶⠷⠸⠹⠺⠻⠼⠽⠾⠿]\s*', '', name)
    clean_name = re.sub(r'\s*\(node\)$', '', clean_name)
    return clean_name

def find_claude_session(iterm_name):
    """根据 iTerm session 名称找到对应的 Claude Code session"""
    # Claude Code session 按时间排序，找最近的
    projects_dir = CLAUDE_DIR / "projects" / "-Users-haoyangpang"
    if not projects_dir.exists():
        return None

    # 获取所有 session 文件并按修改时间排序
    session_files = sorted(
        projects_dir.glob("*.jsonl"),
        key=lambda x: x.stat().st_mtime,
        reverse=True
    )

    clean_name = extract_session_id_from_name(iterm_name).lower()

    # 遍历最近的 session 文件，查找匹配的
    for sf in session_files[:50]:  # 只检查最近50个
        try:
            with open(sf, 'r') as f:
                for line in f:
                    try:
                        data = json.loads(line)
                        if data.get('type') == 'summary' and 'title' in data.get('data', {}):
                            title = data['data']['title'].lower()
                            if clean_name in title or title in clean_name:
                                return sf.stem
                        # 也检查 slug
                        if 'slug' in data:
                            return sf.stem
                    except:
                        continue
                # 如果没找到 title，返回第一个有效的 session
                return sf.stem
        except:
            continue
    return None

def get_session_details(session_id):
    """获取 Claude Code session 的详细信息"""
    projects_dir = CLAUDE_DIR / "projects" / "-Users-haoyangpang"
    session_file = projects_dir / f"{session_id}.jsonl"

    if not session_file.exists():
        return None

    details = {
        "id": session_id,
        "title": None,
        "slug": None,
        "messages": [],
        "tools_used": [],
        "files_touched": set(),
        "summary_steps": [],
        "last_activity": None,
        "created": None,
    }

    try:
        with open(session_file, 'r') as f:
            lines = f.readlines()

        for line in lines:
            try:
                data = json.loads(line)

                # 获取时间戳
                if 'timestamp' in data:
                    ts = data['timestamp']
                    if isinstance(ts, str):
                        details['last_activity'] = ts
                    if not details['created']:
                        details['created'] = ts

                # 获取 slug
                if 'slug' in data and not details['slug']:
                    details['slug'] = data['slug']

                # 获取 summary title
                if data.get('type') == 'summary':
                    if 'title' in data.get('data', {}):
                        details['title'] = data['data']['title']
                    if 'summary' in data.get('data', {}):
                        details['summary_steps'].append(data['data']['summary'][:200])

                # 获取用户消息
                if data.get('type') == 'user':
                    msg = data.get('message', {})
                    content = msg.get('content', [])
                    if isinstance(content, list):
                        for c in content:
                            if isinstance(c, dict) and c.get('type') == 'text':
                                text = c.get('text', '')[:150]
                                if text and not text.startswith('{'):
                                    details['messages'].append({
                                        'role': 'user',
                                        'text': text
                                    })
                    elif isinstance(content, str):
                        details['messages'].append({
                            'role': 'user',
                            'text': content[:150]
                        })

                # 获取 assistant 消息
                if data.get('type') == 'assistant':
                    msg = data.get('message', {})
                    content = msg.get('content', [])
                    if isinstance(content, list):
                        for c in content:
                            if isinstance(c, dict):
                                if c.get('type') == 'text':
                                    text = c.get('text', '')[:150]
                                    if text:
                                        details['messages'].append({
                                            'role': 'assistant',
                                            'text': text
                                        })
                                elif c.get('type') == 'tool_use':
                                    tool_name = c.get('name', '')
                                    if tool_name:
                                        details['tools_used'].append(tool_name)
                                        # 提取文件路径
                                        inp = c.get('input', {})
                                        if 'file_path' in inp:
                                            details['files_touched'].add(inp['file_path'])
                                        if 'path' in inp:
                                            details['files_touched'].add(inp['path'])

            except json.JSONDecodeError:
                continue

    except Exception as e:
        print(f"Error reading session: {e}")
        return None

    # 转换 set 为 list
    details['files_touched'] = list(details['files_touched'])[:20]
    # 只保留最近的消息
    details['messages'] = details['messages'][-20:]
    # 去重 tools
    details['tools_used'] = list(set(details['tools_used']))

    return details

def load_saved_data():
    """加载保存的标签和笔记"""
    if DATA_FILE.exists():
        data = json.loads(DATA_FILE.read_text())
        if "pinned" not in data:
            data["pinned"] = {}  # iterm_id → claude_session_id
        return data
    return {"sessions": {}, "groups": {}, "pinned": {}}

def save_data(data):
    """保存数据"""
    DATA_FILE.write_text(json.dumps(data, indent=2, ensure_ascii=False))

@app.route('/')
def index():
    return render_template('index.html')

@app.route('/api/sessions')
def api_sessions():
    """获取所有 session 信息（包含 Claude Code session 摘要）"""
    iterm_sessions = get_iterm_sessions()
    saved_data = load_saved_data()
    sessions_index = load_sessions_index()

    result = []
    for s in iterm_sessions:
        # 匹配策略：手动绑定 → 名称/内容匹配 → 放弃
        matched_claude = None

        # 0. 手动绑定（最优先）
        pinned_sid = saved_data.get("pinned", {}).get(s["id"])
        if pinned_sid:
            matched_claude = next((e for e in sessions_index if e.get("sessionId") == pinned_sid), None)

        if not matched_claude:
            matched_claude = match_session_to_claude(s["name"], sessions_index)

        cwd = get_cwd_from_tty(s["tty"])

        # 获取卡片统计
        claude_id = matched_claude.get("sessionId") if matched_claude else None
        card_stats = get_session_card_stats(claude_id, sessions_index) if claude_id else None

        session_info = {
            "iterm_id": s["id"],
            "iterm_name": s["name"],
            "clean_name": extract_session_id_from_name(s["name"]),
            "tty": s["tty"],
            "window_id": s["window_id"],
            "tags": saved_data.get("sessions", {}).get(s["id"], {}).get("tags", []),
            "notes": saved_data.get("sessions", {}).get(s["id"], {}).get("notes", ""),
            "status": "active",
            "detected_cwd": shorten_path(cwd) if cwd else None,
            # Claude Code 增强信息
            "project_path": shorten_path(matched_claude.get("projectPath")) if matched_claude else None,
            "summary": matched_claude.get("summary") if matched_claude else None,
            "last_active": get_relative_time(matched_claude.get("modified")) if matched_claude else None,
            "message_count": matched_claude.get("messageCount") if matched_claude else None,
            "claude_session_id": matched_claude.get("sessionId") if matched_claude else None,
            "auto_title": auto_title(matched_claude) if matched_claude else None,
            # 卡片统计
            "last_tool": card_stats.get("last_tool") if card_stats else None,
            "tool_stats": {"reads": card_stats["reads"], "writes": card_stats["writes"], "execs": card_stats["execs"]} if card_stats else None,
            "top_files": card_stats.get("top_files", []) if card_stats else [],
        }
        result.append(session_info)

    return jsonify(result)

@app.route('/api/session/<iterm_id>/details')
def api_session_details(iterm_id):
    """获取 session 详细信息"""
    # 先获取 iTerm session 信息
    iterm_sessions = get_iterm_sessions()
    iterm_session = next((s for s in iterm_sessions if s["id"] == iterm_id), None)

    if not iterm_session:
        return jsonify({"error": "Session not found"}), 404

    # 找到对应的 Claude session
    claude_session_id = find_claude_session(iterm_session["name"])

    details = None
    if claude_session_id:
        details = get_session_details(claude_session_id)

    return jsonify({
        "iterm": iterm_session,
        "claude": details
    })

@app.route('/api/session/<iterm_id>/pin', methods=['POST'])
def api_pin_session(iterm_id):
    """手动绑定 iTerm session 到 Claude session"""
    data = load_saved_data()
    claude_session_id = request.json.get("claude_session_id", "")
    if claude_session_id:
        data["pinned"][iterm_id] = claude_session_id
    else:
        data["pinned"].pop(iterm_id, None)
    save_data(data)
    _sessions_cache["data"] = None  # 清缓存
    return jsonify({"success": True})


@app.route('/api/recent-sessions')
def api_recent_sessions():
    """获取最近活跃的 Claude sessions（用于手动绑定选择器）"""
    sessions_index = load_sessions_index()
    result = []
    for entry in sessions_index[:30]:  # 最近 30 个
        first_prompt = entry.get("firstPrompt", "")[:80]
        summary = entry.get("summary", "")
        result.append({
            "session_id": entry.get("sessionId"),
            "summary": summary,
            "first_prompt": first_prompt,
            "auto_title": auto_title(entry),
            "project_path": shorten_path(entry.get("projectPath", "")),
            "last_active": get_relative_time(entry.get("modified")),
            "message_count": entry.get("messageCount", 0),
        })
    return jsonify(result)


@app.route('/api/session/<session_id>/timeline')
def api_session_timeline(session_id):
    """获取 session 的操作时间线（倒序，最近在前）"""
    sessions_index = load_sessions_index()
    events = parse_session_timeline(session_id, sessions_index)
    limit = request.args.get("limit", 50, type=int)
    total = len(events)
    offset = request.args.get("offset", 0, type=int)
    sliced = events[offset:offset + limit]
    return jsonify({"session_id": session_id, "events": sliced, "total": total, "has_more": offset + limit < total})


@app.route('/api/session/<iterm_id>/tag', methods=['POST'])
def api_add_tag(iterm_id):
    """添加标签"""
    data = load_saved_data()
    tag = request.json.get('tag', '')

    if iterm_id not in data["sessions"]:
        data["sessions"][iterm_id] = {"tags": [], "notes": ""}

    if tag and tag not in data["sessions"][iterm_id]["tags"]:
        data["sessions"][iterm_id]["tags"].append(tag)

    save_data(data)
    return jsonify({"success": True})

@app.route('/api/session/<iterm_id>/tag', methods=['DELETE'])
def api_remove_tag(iterm_id):
    """删除标签"""
    data = load_saved_data()
    tag = request.json.get('tag', '')

    if iterm_id in data["sessions"] and tag in data["sessions"][iterm_id].get("tags", []):
        data["sessions"][iterm_id]["tags"].remove(tag)

    save_data(data)
    return jsonify({"success": True})

@app.route('/api/session/<iterm_id>/note', methods=['POST'])
def api_update_note(iterm_id):
    """更新笔记"""
    data = load_saved_data()
    note = request.json.get('note', '')

    if iterm_id not in data["sessions"]:
        data["sessions"][iterm_id] = {"tags": [], "notes": ""}

    data["sessions"][iterm_id]["notes"] = note
    save_data(data)
    return jsonify({"success": True})

@app.route('/api/session/<iterm_id>/focus', methods=['POST'])
def api_focus_session(iterm_id):
    """激活并聚焦到指定的 iTerm 窗口"""
    # 获取 window_id
    iterm_sessions = get_iterm_sessions()
    session = next((s for s in iterm_sessions if s["id"] == iterm_id), None)

    if not session:
        return jsonify({"error": "Session not found"}), 404

    window_id = session["window_id"]

    # 使用 AppleScript 激活窗口
    script = f'''
    tell application "iTerm2"
        activate
        repeat with w in windows
            if id of w is {window_id} then
                select w
                return "OK"
            end if
        end repeat
        return "NOT_FOUND"
    end tell
    '''

    result = subprocess.run(['osascript', '-e', script], capture_output=True, text=True)

    if "OK" in result.stdout:
        return jsonify({"success": True, "window_id": window_id})
    else:
        return jsonify({"error": "Window not found"}), 404

@app.route('/api/history')
def api_history():
    """获取所有 Claude Code session 历史"""
    sessions_index = load_sessions_index()

    result = []
    for entry in sessions_index:
        result.append({
            "session_id": entry.get("sessionId"),
            "summary": entry.get("summary"),
            "custom_title": entry.get("customTitle"),
            "auto_title": auto_title(entry),
            "project_path": shorten_path(entry.get("projectPath")),
            "full_project_path": entry.get("projectPath"),
            "last_active": get_relative_time(entry.get("modified")),
            "modified": entry.get("modified"),
            "message_count": entry.get("messageCount"),
            "first_prompt": entry.get("firstPrompt", "")[:100],
            "git_branch": entry.get("gitBranch"),
        })

    return jsonify(result)


@app.route('/api/session/<session_id>/resume', methods=['POST'])
def api_resume_session(session_id):
    """在新 iTerm 窗口中恢复 Claude Code session"""
    # 获取 session 的项目路径
    sessions_index = load_sessions_index()
    session = next((s for s in sessions_index if s.get("sessionId") == session_id), None)

    project_path = session.get("projectPath", str(Path.home())) if session else str(Path.home())

    # 使用 AppleScript 在新窗口中启动 claude --resume
    script = f'''
    tell application "iTerm2"
        activate
        set newWindow to (create window with default profile)
        tell current session of newWindow
            write text "cd \\"{project_path}\\" && claude --resume {session_id}"
        end tell
    end tell
    '''

    result = subprocess.run(['osascript', '-e', script], capture_output=True, text=True)

    if result.returncode == 0:
        return jsonify({"success": True, "session_id": session_id})
    else:
        return jsonify({"error": result.stderr}), 500


@app.route('/api/groups')
def api_groups():
    """获取分组统计"""
    data = load_saved_data()
    iterm_sessions = get_iterm_sessions()

    groups = {}
    ungrouped = 0

    for s in iterm_sessions:
        tags = data.get("sessions", {}).get(s["id"], {}).get("tags", [])
        if not tags:
            ungrouped += 1
        else:
            for tag in tags:
                groups[tag] = groups.get(tag, 0) + 1

    return jsonify({
        "groups": groups,
        "ungrouped": ungrouped,
        "total": len(iterm_sessions)
    })

if __name__ == '__main__':
    print("🚀 iTerm Dashboard 启动中...")
    print("📍 访问 http://localhost:5050")
    app.run(host='0.0.0.0', port=5050, debug=True)
