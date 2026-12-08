"""Public, per-task model selection shown with an Agent reply."""


def route_footer(route):
    if not isinstance(route, dict) or not route.get("backend"):
        return ""
    backend = route["backend"]
    cli = {"opencode": "OpenCode", "claude-code": "Claude Code"}.get(backend, backend)
    fields = [cli]
    if route.get("vendor"):
        fields.append(route["vendor"])
    if route.get("model"):
        fields.append(route["model"])
    elif route.get("profile"):
        fields.append("模型配置 " + route["profile"])
    if route.get("model") or route.get("profile") or route.get("effort"):
        fields.append("推理强度 " + (route.get("effort") or "模型默认"))
    label = "本轮已选（CLI 未启动）" if route.get("executed") is False else "本轮执行"
    return label + " · " + " · ".join(fields)


def strip_route_footer(body, footer):
    if footer:
        body = body.rstrip()
        while body == footer or body.endswith("\n" + footer):
            body = body.removesuffix(footer).rstrip()
    return body
