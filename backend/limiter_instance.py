from slowapi import Limiter

from security import get_client_ip

# Key rate limits on the proxy-appended client IP, not the forgeable leftmost
# X-Forwarded-For entry that uvicorn copies into request.client.host.
limiter = Limiter(key_func=get_client_ip)
