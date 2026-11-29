import os

DEFAULT_HTTP_PORT = 8080


def http_port():
    value = os.getenv('PORT', str(DEFAULT_HTTP_PORT))
    if value.isascii() and value.isdecimal() and len(value) <= 5:
        port = int(value)
        if 1 <= port <= 65535:
            return port
    raise ValueError('PORT должен быть целым числом от 1 до 65535')
