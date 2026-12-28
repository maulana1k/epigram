async def get():
    """GET /: a plain route. The returned dict is sent as JSON."""
    return {"message": "hello from {{project_name}}"}
