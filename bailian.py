import requests

DEFAULT_BASE = "https://dashscope.aliyuncs.com/compatible-mode/v1"

def test_api(api_key: str, base_url: str, model: str, timeout=20):
    if not api_key.strip():
        return False, "API Key 为空"
    if not model.strip():
        return False, "模型名称为空"
    base = (base_url or DEFAULT_BASE).strip().rstrip("/")
    url = base + "/chat/completions"
    payload = {
        "model": model.strip(),
        "messages": [{"role": "user", "content": "请只回复：连接成功"}],
        "max_tokens": 20,
        "temperature": 0
    }
    try:
        r = requests.post(url, headers={"Authorization": f"Bearer {api_key.strip()}", "Content-Type": "application/json"},
                          json=payload, timeout=timeout)
        if r.status_code == 200:
            data = r.json()
            content = (((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
            return True, f"连接成功；模型响应：{str(content)[:120]}"
        try:
            body = r.json()
            msg = body.get("message") or body.get("error", {}).get("message") or str(body)[:500]
        except Exception:
            msg = r.text[:500]
        return False, f"HTTP {r.status_code}：{msg}"
    except requests.Timeout:
        return False, f"请求超时（{timeout} 秒）"
    except requests.RequestException as e:
        return False, f"网络/连接错误：{e}"
    except Exception as e:
        return False, f"接口响应解析失败：{e}"
