"""A read-only object: the harness's probe of which device tokens
authenticate on a box (S9)."""


def GET(request):
    return {"status": "ok"}
