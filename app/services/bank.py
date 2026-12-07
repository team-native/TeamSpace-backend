import base64
import json
import threading
import time
from datetime import date, datetime, timedelta
from typing import Any, Protocol
from urllib.parse import quote, unquote_plus
from zoneinfo import ZoneInfo

import requests
from Crypto.Cipher import PKCS1_v1_5
from Crypto.PublicKey import RSA

from app.core.config import Settings


class BankProviderUnavailable(RuntimeError):
    """Raised when no supported bank or open-banking adapter is configured."""


class BankProvider(Protocol):
    def fetch_transactions(
        self, *, since: str | None = None
    ) -> list[dict[str, Any]]: ...


class CodefBankProvider:
    HOSTS = {
        "sandbox": "https://sandbox.codef.io",
        "demo": "https://development.codef.io",
        "prod": "https://api.codef.io",
    }
    TOKEN_URL = "https://oauth.codef.io/oauth/token"
    TRANSACTION_PATH = "/v1/kr/bank/p/fast-account/transaction-list"

    def __init__(self, settings: Settings):
        self.settings = settings
        self._token: str | None = None
        self._expiry = 0.0
        self._lock = threading.Lock()

    def _token_value(self, force: bool = False) -> str:
        with self._lock:
            if not force and self._token and time.time() < self._expiry - 60:
                return self._token
            client_id, secret = self.settings.codef_client_id, self.settings.codef_client_secret
            if not client_id or not secret:
                raise BankProviderUnavailable("CODEF client 인증 설정이 필요합니다.")
            basic = base64.b64encode(f"{client_id}:{secret}".encode()).decode()
            try:
                response = requests.post(self.TOKEN_URL, headers={"Authorization": f"Basic {basic}"}, data={"grant_type": "client_credentials", "scope": "read"}, timeout=20)
                response.raise_for_status()
                body = response.json()
            except (requests.RequestException, ValueError) as exc:
                raise BankProviderUnavailable("CODEF 인증 요청에 실패했습니다.") from exc
            if not body.get("access_token"):
                raise BankProviderUnavailable("CODEF 인증 응답에 토큰이 없습니다.")
            self._token = str(body["access_token"])
            self._expiry = time.time() + int(body.get("expires_in", 3600))
            return self._token

    def _encrypted_password(self) -> str:
        key_text, password = self.settings.codef_public_key, self.settings.bank_account_password
        if not key_text or not password:
            raise BankProviderUnavailable("CODEF 공개 키 및 계좌 비밀번호 설정이 필요합니다.")
        try:
            key = RSA.import_key(base64.b64decode(key_text))
            return base64.b64encode(PKCS1_v1_5.new(key).encrypt(password.encode())).decode()
        except (ValueError, TypeError) as exc:
            raise BankProviderUnavailable("CODEF 공개 키 형식을 확인해주세요.") from exc

    def _fetch_range(self, start: date, end: date) -> dict[str, Any]:
        host = self.HOSTS.get(self.settings.codef_env.casefold())
        if not host:
            raise BankProviderUnavailable("CODEF_ENV 설정은 sandbox, demo, prod 중 하나여야 합니다.")
        body = {
            "organization": self.settings.bank_org,
            "account": self.settings.bank_account_number,
            "accountPassword": self._encrypted_password(),
            "identity": self.settings.bank_identity,
            "startDate": start.strftime("%Y%m%d"),
            "endDate": end.strftime("%Y%m%d"),
            "orderBy": "1",
        }
        for attempt in range(2):
            try:
                response = requests.post(host + self.TRANSACTION_PATH, headers={"Authorization": f"Bearer {self._token_value(force=attempt > 0)}", "Content-Type": "application/json"}, data=quote(json.dumps(body, ensure_ascii=False)), timeout=45)
                if response.status_code == 401 and attempt == 0:
                    continue
                response.raise_for_status()
                result = json.loads(unquote_plus(response.text))
            except (requests.RequestException, ValueError) as exc:
                raise BankProviderUnavailable("CODEF 거래 조회 요청에 실패했습니다.") from exc
            status = result.get("result", {})
            if status.get("code") != "CF-00000":
                raise BankProviderUnavailable(f"CODEF 거래 조회 실패 ({status.get('code', 'UNKNOWN')}).")
            return result.get("data", {})
        raise BankProviderUnavailable("CODEF 인증 토큰 갱신에 실패했습니다.")

    def fetch_transactions(self, *, since: str | None = None) -> list[dict[str, Any]]:
        if not self.settings.bank_account_number or not self.settings.bank_identity:
            raise BankProviderUnavailable("BANK_ACCOUNT 및 BANK_IDENTITY 설정이 필요합니다.")
        today = datetime.now(ZoneInfo("Asia/Seoul")).date()
        try:
            start = date.fromisoformat(since[:10]) if since else today - timedelta(days=7)
        except ValueError as exc:
            raise BankProviderUnavailable("마지막 동기화 날짜 형식이 올바르지 않습니다.") from exc
        rows: list[dict[str, Any]] = []
        while start <= today:
            end = min(start + timedelta(days=29), today)
            data = self._fetch_range(start, end)
            for item in data.get("resTrHistoryList", []):
                day = str(item.get("resAccountTrDate") or "")
                clock = str(item.get("resAccountTrTime") or "000000").zfill(6)
                if len(day) != 8:
                    continue
                incoming = _int_amount(item.get("resAccountIn"))
                outgoing = _int_amount(item.get("resAccountOut"))
                if not incoming and not outgoing:
                    continue
                rows.append({
                    "transactionAt": datetime.strptime(day + clock, "%Y%m%d%H%M%S").replace(tzinfo=ZoneInfo("Asia/Seoul")).isoformat(),
                    "amount": incoming or outgoing,
                    "direction": "입금" if incoming else "출금",
                    "counterparty": item.get("resAccountDesc3") or item.get("resAccountDesc2") or "",
                    "balanceAfter": _int_amount(item.get("resAfterTranBalance")),
                    "transactionId": "|".join((day, clock, str(item.get("resAccountIn", "")), str(item.get("resAccountOut", "")), str(item.get("resAccountDesc3", "")))),
                })
            start = end + timedelta(days=1)
        return rows


def _int_amount(value: Any) -> int:
    try:
        return int(str(value or "0").replace(",", "").strip())
    except ValueError:
        return 0


def get_bank_provider(settings: Settings) -> BankProvider | None:
    """Enable the CODEF adapter only when explicitly selected."""
    if (settings.bank_provider or "").casefold() == "codef":
        return CodefBankProvider(settings)
    return None


def fetch_transactions(
    settings: Settings, *, since: str | None = None
) -> list[dict[str, Any]]:
    provider = get_bank_provider(settings)
    if provider is None:
        raise BankProviderUnavailable(
            "은행 또는 거래내역 조회 서비스가 아직 선택되지 않아 자동 불러오기를 사용할 수 없습니다."
        )
    return provider.fetch_transactions(since=since)
