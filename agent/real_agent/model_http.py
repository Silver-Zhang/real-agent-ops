"""HTTP transport for the isolated model request process."""
import http.client
import urllib.parse


def model_gateway_failure(category, upstream_status=None):
    return {"status": 502, "content_type": "application/json",
            "body": '{"error":{"message":"model gateway failed"}}',
            "error_category": category, "upstream_status": upstream_status}


def request(endpoint, headers, body, timeout):
    url = urllib.parse.urlsplit(endpoint)
    cls = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    connection = cls(url.hostname, url.port, timeout=timeout)
    upstream_status = None
    try:
        connection.request("POST", url.path, body=body.encode(), headers=headers)
        with connection.getresponse() as response:
            upstream_status = response.status
            if not 200 <= upstream_status < 300:
                return model_gateway_failure("upstream_http", upstream_status)
            expected = response.length  # http.client accounts for chunked framing and bodyless statuses
            output = bytearray()
            while chunk := response.read1(65536):
                output.extend(chunk)
            if expected is not None and len(output) != expected:
                return model_gateway_failure("upstream_truncated", upstream_status)
            return {"status": 200, "content_type": response.headers.get("Content-Type", "text/event-stream"),
                    "body": output.decode("utf-8"), "upstream_status": upstream_status}
    except http.client.IncompleteRead:
        return model_gateway_failure("upstream_truncated", upstream_status)
    except TimeoutError:
        return model_gateway_failure("upstream_timeout", upstream_status)
    except Exception:
        return model_gateway_failure("upstream_transport", upstream_status)
    finally:
        connection.close()
