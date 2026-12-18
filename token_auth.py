"""Use an existing platform token without starting a browser or logging in."""

import json
import logging
import time
import requests

from cas_auth import AuthenticationError


VERIFY_URL = "https://ipahw.xjtu.edu.cn/szjy-boot/api/v1/system/user/getInfo"


class TokenExpired(AuthenticationError):
    """The platform rejected authentication with 401; a fresh login is needed."""


def parse_token(value):
    value = value.strip()
    # uni-app stores token / _token either as text or as a typed JSON value. Accept
    # both so the user can copy the entire browser storage value unchanged.
    if value.startswith(('"', '{')):
        try:
            value = json.loads(value)
        except ValueError:
            raise AuthenticationError("SPORT_TOKEN 格式错误，请复制学校网页 token（或 _token）的完整值。") from None
        if isinstance(value, dict):
            value = value.get("token", value.get("data"))
    if not isinstance(value, str):
        raise AuthenticationError("SPORT_TOKEN 没有包含有效的 token 字符串。")
    value = value.strip()
    if value.lower().startswith("bearer "):
        value = value[7:].strip()
    if not value or value.lower() in {"null", "undefined"} or any(char.isspace() for char in value):
        raise AuthenticationError("SPORT_TOKEN 为空或包含多余内容，请只填写 token 值。")
    return value


def _read_user_info(token):
    """Retry only transient failures of the read-only GET, never a login or POST."""
    for delay in (0, 2, 5):
        if delay:
            logging.warning("只读验证接口暂时不可用，将在 %s 秒后重试查询。", delay)
            time.sleep(delay)
        try:
            response = requests.get(VERIFY_URL, headers={"token": token}, timeout=30)
        except requests.exceptions.SSLError:
            raise AuthenticationError("体育平台只读验证接口的 TLS 连接失败，请检查证书和网络。") from None
        except (requests.Timeout, requests.ConnectionError):
            continue
        except requests.RequestException:
            raise AuthenticationError("体育平台的只读验证请求异常，已停止。") from None
        if response.status_code not in (502, 503, 504):
            return response
        if "Retry-After" in response.headers:
            raise AuthenticationError("平台要求稍后再试，本次只读验证已停止。")
    raise AuthenticationError("体育平台的只读验证接口连续 3 次不可用，请稍后重试。")


def verify_token(token):
    response = _read_user_info(token)
    if response.status_code == 401:
        raise TokenExpired("体育平台拒绝了旧 token（HTTP 401），需要重新登录获取令牌。")
    if response.status_code == 403:
        raise AuthenticationError("体育平台拒绝访问（HTTP 403）；不能仅据此判断为 token 过期，请检查会话或访问权限。")
    if response.status_code != 200:
        raise AuthenticationError("体育平台的只读验证接口返回了非成功 HTTP 状态。")
    try:
        payload = response.json()
    except ValueError:
        raise AuthenticationError("体育平台的只读验证接口未返回 JSON。") from None
    if not isinstance(payload, dict):
        raise AuthenticationError("体育平台的只读验证响应格式异常。")
    if payload.get("code") in (401, "401"):
        raise TokenExpired("体育平台拒绝了旧 token（HTTP 200，业务码 401），需要重新登录获取令牌。")
    if payload.get("code") in (403, "403"):
        raise AuthenticationError("体育平台拒绝访问（HTTP 200，业务码 403）；请检查会话或访问权限。")
    if payload.get("success") is not True and payload.get("success") != "true":
        raise AuthenticationError("体育平台未接受该 token，且未返回可自动续登的 401 状态。")
    return token
