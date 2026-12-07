from .media import current_origin


class OriginMiddleware:
    """Remembers the address the request came to, so photo links can be complete."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        token = current_origin.set(request.build_absolute_uri("/").rstrip("/"))
        try:
            return self.get_response(request)
        finally:
            current_origin.reset(token)
