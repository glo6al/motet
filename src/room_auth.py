"""The shared single-header check for the page pass and hook pass."""
import hmac


def header_values(headers, name):
    """HTTP messages retain repeated fields; simple fixture mappings have one."""
    if hasattr(headers, 'get_all'):
        return headers.get_all(name, [])
    return [value for key, value in headers.items() if key.lower() == name.lower()]


def header_key(headers, *keys):
    values = header_values(headers, 'X-Live-Room-Key')
    return (len(values) == 1 and isinstance(values[0], str)
            and any(isinstance(key, str) and bool(key)
                    and hmac.compare_digest(values[0].encode(), key.encode()) for key in keys))
