class SecurityHeadersMiddleware:
    GIST_VIEWS = {"portal:report_detail", "portal:release_detail", "portal:schedule_detail", "portal:schedule_all"}

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        media_policy = ""
        if request.resolver_match and request.resolver_match.view_name in self.GIST_VIEWS:
            media_policy = "media-src 'self' https://www.dropbox.com/scl/fi/ https://*.dl.dropboxusercontent.com; "
        response.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; base-uri 'self'; object-src 'none'; frame-ancestors 'none'; "
            "form-action 'self'; script-src 'self' 'unsafe-inline' https://cdnjs.cloudflare.com; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: https:; frame-src https:; "
            f"{media_policy}connect-src 'self'",
        )
        response.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=(), payment=()")
        response.setdefault("Cross-Origin-Opener-Policy", "same-origin")
        return response
