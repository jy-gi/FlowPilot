"""GitHub Issues backed shared requirement pool."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from urllib.parse import quote

import github_issue_attachments
import github_pr
import git_tree
import requirement_attachments
import sqlite_runtime


APPROVED_LABEL = "fp:approved"
APPROVAL_MARKER = "flowpilot-approval:v1"
APPROVAL_PATTERN = re.compile(
    r"<!--\s*flowpilot-approval:v1\s+digest=([0-9a-f]{64})\s*-->"
)
STATE_LABELS = {
    "doing": "fp:doing",
    "ready": "fp:ready",
}
PRIORITY_LABELS = {value: f"priority:{value}" for value in ("high", "medium", "low")}
LABEL_PRIORITIES = {label.casefold(): value for value, label in PRIORITY_LABELS.items()}
CONTROL_PREFIXES = ("fp:", "priority:")
LABEL_COLORS = {
    "fp:doing": "1f6feb",
    "fp:review": "d29922",
    "fp:ready": "8250df",
    "fp:approved": "2da44e",
    "priority:high": "cf222e",
    "priority:medium": "57606a",
    "priority:low": "8c959f",
}
REVIEW_WRITE_PERMISSIONS = {"write", "maintain", "admin", "owner"}
REVIEW_DENIED_REASON = "仅仓库 owner 或具备写入权限的 collaborator 可通过评审"
MAX_PAGES = 20
MAX_TAGS = 10
MAX_TAG_LENGTH = 30


def repo_info(repo_path, remote="upstream"):
    remote = str(remote or "upstream")
    if remote not in ("upstream", "origin"):
        raise github_pr.GitHubError("不支持的 GitHub 远端，请选择 upstream 或 origin。", 422, "invalid_remote")
    base = git_tree._repo(repo_path)
    info = github_pr.parse_github_remote(git_tree._remote_url(base, remote))
    if not info:
        raise github_pr.GitHubError(
            f"当前仓库没有指向 GitHub 的 {remote} 远端。请先配置该远端或切换 Issue 仓库后再使用 GitHub 需求池。",
            409, "remote_required",
        )
    return {
        **info,
        "remote": remote,
        "default_branch": github_pr._default_branch(base, remote),
    }


def _issue_repo_info(repo_path, card, remote="upstream"):
    full_name = str(card.get("github_repo") or "").strip()
    parts = full_name.split("/")
    if len(parts) == 2 and all(part.strip() for part in parts):
        owner, name = parts[0].strip(), parts[1].strip()
        return {
            "owner": owner,
            "name": name,
            "full_name": f"{owner}/{name}",
            "html_url": f"https://github.com/{owner}/{name}",
            "remote": remote,
            "default_branch": "",
        }
    return repo_info(repo_path, remote)


def issue_id(full_name, number):
    digest = hashlib.sha1(f"{str(full_name).casefold()}#{int(number)}".encode("utf-8")).hexdigest()
    return "gh" + digest[:12]


def _label_names(raw):
    names = []
    for item in raw.get("labels") or []:
        name = item.get("name") if isinstance(item, dict) else item
        if isinstance(name, str) and name.strip() and name.strip() not in names:
            names.append(name.strip())
    return names


def _first_assignee(raw):
    for item in raw.get("assignees") or []:
        login = item.get("login") if isinstance(item, dict) else item
        if isinstance(login, str) and login.strip():
            return login.strip()
    return ""


def _form_value(body, label):
    match = re.search(rf"^###\s*{re.escape(label)}[^\n]*\n+\s*([^\n#]+)", body, re.MULTILINE)
    return match.group(1).strip() if match else ""


def _priority(labels, body):
    for label in labels:
        if label.casefold() in LABEL_PRIORITIES:
            return LABEL_PRIORITIES[label.casefold()]
    value = _form_value(body, "优先级").casefold()
    if value in {"高", "紧急", "high", "urgent"}:
        return "high"
    if value in {"低", "low"}:
        return "low"
    return "medium"


def _status(state, labels, assignee):
    if state == "closed":
        return "done"
    folded = {label.casefold() for label in labels}
    if not assignee:
        return "backlog" if APPROVED_LABEL.casefold() in folded else "pending_review"
    if "fp:review" in folded:
        return "ready"
    for candidate in ("ready", "doing"):
        if STATE_LABELS[candidate].casefold() in folded:
            return candidate
    return "doing"


def approval_fingerprint(title, detail):
    text = json.dumps(
        [
            str(title or "").strip().replace("\r\n", "\n").replace("\r", "\n"),
            str(detail or "").replace("\r\n", "\n").replace("\r", "\n"),
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def approval_comment_body(card):
    digest = approval_fingerprint(card.get("title"), card.get("detail"))
    return (
        "FlowPilot 已批准这条需求。\n\n"
        f"批准时的内容指纹：`{digest}`\n\n"
        f"<!-- {APPROVAL_MARKER} digest={digest} -->"
    )


def comment_approves_issue(comment, card):
    if not isinstance(comment, dict):
        return False
    body = comment.get("body")
    if not isinstance(body, str):
        return False
    digest = approval_fingerprint(card.get("title"), card.get("detail"))
    return digest in APPROVAL_PATTERN.findall(body)


def normalize_issue(raw, full_name):
    """Map one GitHub issue payload to the local requirement card fields."""
    number = int(raw.get("number") or 0)
    labels = _label_names(raw)
    raw_body = raw.get("body") if isinstance(raw.get("body"), str) else ""
    body = github_issue_attachments.strip_managed_block(raw_body)
    assignee = _first_assignee(raw)
    tags = []
    for label in labels:
        folded = label.casefold()
        if folded.startswith(CONTROL_PREFIXES):
            continue
        if len(label) <= MAX_TAG_LENGTH and label not in tags:
            tags.append(label)
    return {
        "id": issue_id(full_name, number),
        "source": "github",
        "github_repo": full_name,
        "github_number": number,
        "github_url": str(raw.get("html_url") or ""),
        "github_updated_at": str(raw.get("updated_at") or ""),
        "title": str(raw.get("title") or ""),
        "detail": body,
        "status": _status(str(raw.get("state") or "open"), labels, assignee),
        "priority": _priority(labels, body),
        "assignee": assignee[:80],
        "tags": tags[:MAX_TAGS],
        "created": str(raw.get("created_at") or ""),
        "updated": str(raw.get("updated_at") or ""),
        "attachment_refs": github_issue_attachments.extract_attachment_refs(
            raw_body, full_name,
        ),
    }


def issue_payload(card, *, attachments=None, extra_refs=None):
    """Build the GitHub issue write payload from a requirement card."""
    status = card.get("status") or "backlog"
    assignee = str(card.get("assignee") or "").strip()
    labels = [PRIORITY_LABELS.get(card.get("priority"), PRIORITY_LABELS["medium"])]
    if status == "backlog":
        labels.insert(0, APPROVED_LABEL)
    elif status in STATE_LABELS:
        labels.insert(0, STATE_LABELS[status])
    for tag in card.get("tags") or []:
        name = str(tag).strip()
        if name and name not in labels and not name.casefold().startswith(CONTROL_PREFIXES):
            labels.append(name)
    body = github_issue_attachments.strip_managed_block(
        str(card.get("detail") or "")
    )
    if attachments is not None or extra_refs is not None:
        body = github_issue_attachments.render_issue_body(
            body,
            list(attachments or []),
            repo=str(card.get("github_repo") or ""),
            extra_refs=extra_refs,
        )
    return {
        "title": str(card.get("title") or "").strip(),
        "body": body,
        "labels": labels,
        "state": "closed" if status == "done" else "open",
        "assignees": [assignee] if assignee and status not in ("backlog", "pending_review") else [],
    }


def _ensure_labels(client, token, info, names):
    if not names:
        return
    raw = github_pr._request_json(
        client, "GET", f"{github_pr._repo_path(info)}/labels", token,
        params={"per_page": 100},
    )
    existing = {item.get("name") for item in raw if isinstance(item, dict)} if isinstance(raw, list) else set()
    for name in names:
        if name in existing:
            continue
        try:
            github_pr._request_json(
                client, "POST", f"{github_pr._repo_path(info)}/labels", token,
                payload={"name": name, "color": LABEL_COLORS.get(name, "ededed")},
            )
        except github_pr.GitHubError as error:
            if error.code not in {"validation", "request_failed"}:
                raise


def _connection(conn):
    token = github_pr._read_connection(conn)
    row = conn.execute("SELECT login FROM github_connection WHERE id=1").fetchone()
    login = str(row["login"] or "").strip() if row else ""
    return token, login


def current_login(conn):
    token, login = _connection(conn)
    if not login:
        raise github_pr.GitHubError("GitHub 账号信息不完整，请重新连接 GitHub。", 409, "reconnect")
    return login


def _local_attachments_for_card(conn, card):
    requirement_id = str(card.get("id") or "").strip()
    if not requirement_id:
        return []
    try:
        return requirement_attachments.list_for_requirement(conn, requirement_id)
    except sqlite3.Error:
        return []


def _connection_optional(conn):
    try:
        token, login = _connection(conn)
        return token, login, ""
    except (github_pr.GitHubError, sqlite3.Error) as error:
        login = ""
        try:
            row = conn.execute("SELECT login FROM github_connection WHERE id=1").fetchone()
            login = str(row["login"] or "").strip() if row else ""
        except sqlite3.Error:
            login = ""
        message = "请先连接 GitHub。" if isinstance(error, sqlite3.Error) else str(error)
        return "", login, message


def review_permission(
    conn, full_name="", *, repo_path="", remote="upstream", actor="",
):
    """Confirm whether a GitHub account may approve requirements."""
    result = {
        "allowed": False,
        "login": "",
        "permission": "",
        "role_name": "",
        "reason": "",
    }
    token, connected_login, connection_error = _connection_optional(conn)
    login = str(actor or connected_login).strip()
    result["login"] = login
    if connection_error or not token:
        result["reason"] = f"无法确认 GitHub 评审权限：{connection_error or '请先连接 GitHub。'}"
        return result
    if not login:
        result["reason"] = "GitHub 账号信息不完整，请重新连接 GitHub 后再评审。"
        return result

    target = str(full_name or "").strip()
    owner, name = "", ""
    if target:
        owner, _, name = target.partition("/")
    elif repo_path:
        try:
            info = repo_info(repo_path, remote)
            owner, name = info["owner"], info["name"]
        except (github_pr.GitHubError, git_tree.GitError) as error:
            result["reason"] = f"无法确认当前看板关联的 GitHub 仓库：{error}"
            return result
    if not owner or not name or "/" in name:
        result["reason"] = "无法确认当前看板关联的 GitHub 仓库，不能验证评审权限。"
        return result

    info = {"owner": owner, "name": name, "full_name": f"{owner}/{name}"}
    try:
        with github_pr._make_client(token) as client:
            try:
                raw = github_pr._request_json(
                    client, "GET",
                    f"{github_pr._repo_path(info)}/collaborators/{quote(login, safe='')}/permission",
                    token,
                )
            except github_pr.GitHubError as error:
                if error.status_code not in (403, 404):
                    raise
                try:
                    repository = github_pr._request_json(
                        client, "GET", github_pr._repo_path(info), token,
                    )
                except github_pr.GitHubError as repository_error:
                    if repository_error.status_code in (403, 404):
                        result["reason"] = REVIEW_DENIED_REASON
                    else:
                        result["reason"] = f"无法确认 GitHub 评审权限：{repository_error}"
                    return result
                permissions = (
                    repository.get("permissions")
                    if isinstance(repository, dict) and isinstance(repository.get("permissions"), dict)
                    else {}
                )
                inferred = ""
                for key, role in (("admin", "admin"), ("maintain", "maintain"), ("push", "write")):
                    if permissions.get(key):
                        inferred = role
                        break
                is_owner = login.casefold() == owner.casefold()
                connected = login.casefold() == connected_login.casefold()
                raw = {
                    "permission": (inferred if connected else "") or ("admin" if is_owner else ""),
                    "role_name": "owner" if is_owner else (inferred if connected else ""),
                }
    except github_pr.GitHubError as error:
        result["reason"] = f"无法确认 GitHub 评审权限：{error}"
        return result
    if not isinstance(raw, dict):
        result["reason"] = "无法确认 GitHub 评审权限：GitHub 返回的权限信息无效。"
        return result

    permission = str(raw.get("permission") or "").strip().lower()
    role_name = str(raw.get("role_name") or "").strip().lower()
    result["permission"] = permission
    result["role_name"] = role_name
    is_owner = login.casefold() == owner.casefold()
    allowed = (
        is_owner
        or permission in REVIEW_WRITE_PERMISSIONS
        or role_name in REVIEW_WRITE_PERMISSIONS
    )
    result["allowed"] = allowed
    if allowed:
        result["reason"] = (
            "当前账号是仓库 owner，可通过评审。"
            if is_owner else "当前账号具备仓库写权限，可通过评审。"
        )
    else:
        result["reason"] = REVIEW_DENIED_REASON
    return result


def record_approval(conn, repo_path, card, remote="upstream"):
    token, _ = _connection(conn)
    info = _issue_repo_info(repo_path, card, remote)
    number = int(card.get("github_number") or 0)
    if number <= 0:
        raise github_pr.GitHubError("这条需求没有关联 GitHub Issue。", 409, "not_linked")
    sqlite_runtime.release_write_transaction(conn, "记录 GitHub 需求批准")
    with github_pr._make_client(token) as client:
        return github_pr._request_json(
            client,
            "POST",
            f"{github_pr._repo_path(info)}/issues/{number}/comments",
            token,
            payload={"body": approval_comment_body(card)},
        )


def approval_is_valid(conn, repo_path, card, remote="upstream", permission_cache=None):
    number = int(card.get("github_number") or 0)
    full_name = str(card.get("github_repo") or "").strip()
    if number <= 0 or "/" not in full_name:
        return False
    token, _ = _connection(conn)
    info = _issue_repo_info(repo_path, card, remote)
    sqlite_runtime.release_write_transaction(conn, "核验 GitHub 需求批准")
    comments = []
    try:
        with github_pr._make_client(token) as client:
            for page in range(1, MAX_PAGES + 1):
                batch = github_pr._request_json(
                    client,
                    "GET",
                    f"{github_pr._repo_path(info)}/issues/{number}/comments",
                    token,
                    params={"page": page, "per_page": 100},
                )
                if not isinstance(batch, list):
                    return False
                comments.extend(batch)
                if len(batch) < 100:
                    break
    except (github_pr.GitHubError, git_tree.GitError):
        return False
    permissions = permission_cache if isinstance(permission_cache, dict) else {}
    for comment in reversed(comments):
        if not comment_approves_issue(comment, card):
            continue
        user = comment.get("user") if isinstance(comment, dict) else None
        login = str(user.get("login") or "").strip() if isinstance(user, dict) else ""
        if not login:
            continue
        key = (full_name.casefold(), login.casefold())
        if key not in permissions:
            permissions[key] = bool(review_permission(
                conn, full_name, actor=login, remote=remote,
            ).get("allowed"))
        if permissions[key]:
            return True
    return False


def _normalize_pulled_issue(
    conn, repo_path, raw, full_name, remote="upstream", permission_cache=None,
):
    card = normalize_issue(raw, full_name)
    if card["status"] == "backlog" and not approval_is_valid(
        conn, repo_path, card, remote=remote, permission_cache=permission_cache,
    ):
        card["status"] = "pending_review"
    return card


def pull_issues(conn, repo_path, remote="upstream"):
    token, _ = _connection(conn)
    info = repo_info(repo_path, remote)
    cards = []
    sqlite_runtime.release_write_transaction(conn, "同步 GitHub Issue 列表")
    permission_cache = {}
    with github_pr._make_client(token) as client:
        for page in range(1, MAX_PAGES + 1):
            batch = github_pr._request_json(
                client, "GET", f"{github_pr._repo_path(info)}/issues", token,
                params={"state": "all", "page": page, "per_page": 100,
                        "sort": "updated", "direction": "desc"},
            )
            if not isinstance(batch, list):
                break
            for item in batch:
                if isinstance(item, dict) and "pull_request" not in item:
                    cards.append(_normalize_pulled_issue(
                        conn, repo_path, item, info["full_name"], remote=remote,
                        permission_cache=permission_cache,
                    ))
            if len(batch) < 100:
                break
    return {"repository": info, "issues": cards}


def pull_issue(conn, repo_path, card, remote="upstream"):
    """Fetch the latest remote state of one linked GitHub Issue."""
    token, _ = _connection(conn)
    info = _issue_repo_info(repo_path, card, remote)
    sqlite_runtime.release_write_transaction(conn, "读取 GitHub Issue 状态")
    number = int(card.get("github_number") or 0)
    if number <= 0:
        raise github_pr.GitHubError("这条需求没有关联 GitHub Issue。", 409, "not_linked")
    with github_pr._make_client(token) as client:
        raw = github_pr._request_json(
            client, "GET", f"{github_pr._repo_path(info)}/issues/{number}", token,
        )
    normalized = _normalize_pulled_issue(
        conn, repo_path, raw, info["full_name"], remote=remote,
    )
    if normalized.get("github_number"):
        github_issue_attachments.sync_issue_attachments(
            conn,
            repo_path,
            normalized,
            remote=remote,
        )
    return normalized


def create_issue(conn, repo_path, card, remote="upstream"):
    token, _ = _connection(conn)
    info = repo_info(repo_path, remote)
    payload = issue_payload(card)
    sqlite_runtime.release_write_transaction(conn, "创建 GitHub Issue")
    with github_pr._make_client(token) as client:
        _ensure_labels(client, token, info, payload["labels"])
        raw = github_pr._request_json(
            client, "POST", f"{github_pr._repo_path(info)}/issues", token, payload=payload,
        )
    return normalize_issue(raw, info["full_name"])


def update_issue(
    conn,
    repo_path,
    card,
    remote="upstream",
    *,
    detail_changed=True,
):
    token, _ = _connection(conn)
    info = _issue_repo_info(repo_path, card, remote)
    sqlite_runtime.release_write_transaction(conn, "同步 GitHub Issue 状态")
    number = int(card.get("github_number") or 0)
    if number <= 0:
        raise github_pr.GitHubError("这条需求没有关联 GitHub Issue。", 409, "not_linked")
    requirement_id = str(card.get("id") or "").strip()
    with github_issue_attachments.requirement_attachment_lock(requirement_id):
        with github_pr._make_client(token) as client:
            remote_detail, current_refs = (
                github_issue_attachments.fetch_issue_attachment_context(
                    str(info.get("full_name") or card.get("github_repo") or ""),
                    number,
                    token=token,
                    client=client,
                )
            )
            body_card = card if detail_changed else {**card, "detail": remote_detail}
            payload = issue_payload(
                body_card,
                attachments=_local_attachments_for_card(conn, card),
                extra_refs=current_refs,
            )
            _ensure_labels(client, token, info, payload["labels"])
            raw = github_pr._request_json(
                client, "PATCH", f"{github_pr._repo_path(info)}/issues/{number}", token,
                payload=payload,
            )
    return normalize_issue(raw, info["full_name"])


def _set_issue_state(conn, repo_path, card, state, remote="upstream"):
    token, _ = _connection(conn)
    info = _issue_repo_info(repo_path, card, remote)
    sqlite_runtime.release_write_transaction(conn, "更新 GitHub Issue 开关状态")
    number = int(card.get("github_number") or 0)
    if number <= 0:
        raise github_pr.GitHubError("这条需求没有关联 GitHub Issue。", 409, "not_linked")
    with github_pr._make_client(token) as client:
        raw = github_pr._request_json(
            client, "PATCH", f"{github_pr._repo_path(info)}/issues/{number}", token,
            payload={"state": state},
        )
    if not isinstance(raw, dict):
        raise github_pr.GitHubError("GitHub 返回的 Issue 信息无效。", 502, "invalid_response")
    return normalize_issue(raw, info["full_name"])


def close_issue(conn, repo_path, card, remote="upstream"):
    """Move a GitHub issue to the board trash using collaborator write access."""
    return _set_issue_state(conn, repo_path, card, "closed", remote)


def reopen_issue(conn, repo_path, card, remote="upstream"):
    """Restore a closed GitHub issue from the board trash."""
    return _set_issue_state(conn, repo_path, card, "open", remote)
