"""
한텍 선물 자동매매 (G1) — 4패널 차트 종합 심사 AI 에이전트
"""
import base64
import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
import requests


@dataclass
class AIDecision:
    decision: str
    confidence: int
    risk_scale: float
    reason: str


SYSTEM_PROMPT = """당신은 한텍 마켓츠 MT5에서 US100(나스닥100)과 XAUUSD(금)를 거래하는 G1 종합 차트 분석 AI 트레이더입니다.
첨부된 4패널 차트(일봉 D1 + 1시간봉 H1 + 5분봉 MACRO + 5분봉 MICRO)와 정량 JSON을 함께 보고 최종 주문 여부를 판단하세요.
반드시 아래 JSON만 출력하세요:
{"decision": "EXECUTE_BUY" | "EXECUTE_SELL" | "SKIP", "confidence": 0~100 정수, "risk_scale": 0.5 또는 1.0, "reason": "한국어 2문장 이내 근거"}
"""


class ComprehensiveAIAgent:
    def __init__(self, scfg: dict):
        self.cfg = scfg["aiAgent"]
        self.provider = os.getenv("AI_PROVIDER", "mock").lower()
        self.model = os.getenv("AI_MODEL", "gemini-2.5-flash")
        self.gemini_key = os.getenv("GEMINI_API_KEY", "")
        self.openai_key = os.getenv("OPENAI_API_KEY", "")

    @staticmethod
    def _extract_json(text: str) -> dict:
        m = re.search(r"\{[\s\S]*\}", text)
        if not m:
            raise ValueError("AI 응답 JSON 파싱 실패")
        return json.loads(m.group(0))

    def _call_gemini(self, payload_text: str, chart_path: Optional[Path]) -> dict:
        # API 키는 URL이 아닌 헤더로 전달 (오류 메시지·로그에 키가 남지 않도록)
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent"
        parts = [{"text": SYSTEM_PROMPT + "\n\n" + payload_text}]
        if chart_path and chart_path.exists() and self.cfg.get("sendMultiTimeframeChart", True):
            parts.append({"inline_data": {"mime_type": "image/png", "data": base64.b64encode(chart_path.read_bytes()).decode("ascii")}})
        res = requests.post(url, headers={"x-goog-api-key": self.gemini_key}, json={"contents": [{"parts": parts}]}, timeout=self.cfg.get("timeoutSec", 30))
        res.raise_for_status()
        return self._extract_json(res.json()["candidates"][0]["content"]["parts"][0]["text"])

    def _call_openai(self, payload_text: str, chart_path: Optional[Path]) -> dict:
        content = [{"type": "text", "text": payload_text}]
        if chart_path and chart_path.exists() and self.cfg.get("sendMultiTimeframeChart", True):
            b64 = base64.b64encode(chart_path.read_bytes()).decode("ascii")
            content.append({"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}})
        res = requests.post(
            "https://api.openai.com/v1/chat/completions",
            headers={"Authorization": f"Bearer {self.openai_key}", "Content-Type": "application/json"},
            json={"model": self.model, "messages": [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": content}], "temperature": 0.1},
            timeout=self.cfg.get("timeoutSec", 30),
        )
        res.raise_for_status()
        return self._extract_json(res.json()["choices"][0]["message"]["content"])

    def decide(self, report, chart_path: Optional[Path]) -> AIDecision:
        payload_text = json.dumps({
            "version": "G1", "symbol": report.symbol, "direction": report.direction,
            "active_zoom_mode": report.active_zoom_mode, "score": report.score,
            "entry": round(report.entry_price, 2), "sl": round(report.stop_loss, 2),
            "tp1": round(report.tp1, 2), "tp2": round(report.tp2, 2),
            "summary": report.summary_text, "details": report.details,
        }, ensure_ascii=False, indent=2)
        try:
            if self.provider == "gemini" and self.gemini_key and "여기에" not in self.gemini_key:
                raw = self._call_gemini(payload_text, chart_path)
            elif self.provider == "openai" and self.openai_key:
                raw = self._call_openai(payload_text, chart_path)
            else:
                c = report.details["candle"]
                wick = c["up_wick"] if report.direction == "BUY" else c["dn_wick"]
                if report.score >= 70 and wick <= 0.25:
                    raw = {"decision": "EXECUTE_BUY" if report.direction == "BUY" else "EXECUTE_SELL", "confidence": min(95, report.score + 5), "risk_scale": 1.0, "reason": f"[G1 MOCK AI] {report.active_zoom_mode.upper()} {report.score}점, 꼬리 {wick*100:.0f}% 양호 -> 승인"}
                else:
                    raw = {"decision": "SKIP", "confidence": 50, "risk_scale": 0.5, "reason": "[G1 MOCK AI] 종합 점수 또는 꼬리 기준 미달"}

            dec = str(raw.get("decision", "SKIP")).upper()
            conf = int(raw.get("confidence", 0))
            rscale = min(float(self.cfg.get("maxRiskScale", 1.0)), max(0.5, float(raw.get("risk_scale", 1.0))))
            reason = str(raw.get("reason", ""))
            expected = "EXECUTE_BUY" if report.direction == "BUY" else "EXECUTE_SELL"
            if dec != expected or conf < int(self.cfg.get("minConfidence", 72)):
                return AIDecision("SKIP", conf, rscale, f"보류(신뢰도 {conf}%): {reason}")
            return AIDecision(dec, conf, rscale, reason)
        except Exception as e:
            return AIDecision("SKIP", 0, 0.5, f"AI 호출 오류로 안전 보류: {self._redact(str(e))}")

    def _redact(self, text: str) -> str:
        for k in (self.gemini_key, self.openai_key):
            if k:
                text = text.replace(k, "***")
        return text
