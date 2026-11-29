import json
from http.client import HTTPException
from urllib.request import ProxyHandler, build_opener

from settings import http_port


def main():
    try:
        url = f'http://127.0.0.1:{http_port()}/health'
        opener = build_opener(ProxyHandler({}))
        with opener.open(url, timeout=2) as response:
            data = json.load(response)
            return 0 if response.status == 200 and isinstance(data, dict) and data.get('ok') is True else 1
    except (OSError, ValueError, HTTPException):
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
