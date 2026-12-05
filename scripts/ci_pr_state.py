"""Read the current PR body for the verifier's event head."""

import argparse
import json
import os
import re
import sys
from http.client import HTTPException
from pathlib import Path
from urllib.request import HTTPRedirectHandler, Request, build_opener

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("number")
    parser.add_argument("event_head")
    parser.add_argument("output", type=Path)
    parser.add_argument("--from-json", type=Path)
    args = parser.parse_args()
    try:
        args.output.unlink(missing_ok=True)
        if not re.fullmatch(r"[0-9]+", args.number):
            parser.error("invalid PR number")
        if not re.fullmatch(r"[0-9a-f]{40}", args.event_head):
            parser.error("invalid event head SHA")
        if args.from_json is not None:
            payload = json.loads(args.from_json.read_bytes())
        else:
            repo = os.environ.get("GITHUB_REPOSITORY", "")
            token = os.environ.get("GITHUB_TOKEN", "")
            if not token or not re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+", repo):
                parser.error("missing token or invalid repository")
            if repo.split("/", 1)[1] in {".", ".."}:
                parser.error("invalid repository")
            request = Request(
                f"https://api.github.com/repos/{repo}/pulls/{args.number}",
                headers={"Authorization": f"Bearer {token}",
                         "Accept": "application/vnd.github+json",
                         "X-GitHub-Api-Version": "2022-11-28"},
            )
            with build_opener(NoRedirect()).open(request, timeout=15) as response:
                payload = json.load(response)
        if payload["head"]["sha"] != args.event_head:
            parser.error("current PR head differs from the event head")
        body = payload["body"]
        if body is not None and not isinstance(body, str):
            parser.error("invalid PR body")
        args.output.write_bytes((body or "").encode("utf-8"))
    except (OSError, HTTPException, ValueError, TypeError, KeyError, RecursionError):
        print("ci_pr_state: could not read current PR state or write its body", file=sys.stderr)
        return 2
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
