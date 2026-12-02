"""Offline public-demo admission, provider accounting and response contracts."""
import json
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import patch

import requests

from answering.src import api, config, context, groq_keys, llm, query_plan, rate_limit, service
from security_tests.groq_rotation import response
from security_tests.phase1_identity_boundary import api_server

ORIGIN = 'https://demo.example'
MESSAGES = [{'role': 'user', 'content': 'café'}]
DRAFT = 'Temporary draft about the settlement.'
REVIEWED = 'Reviewed settlement answer.'


def completion(text, usage=None):
    result = response()
    result.json.return_value = {'choices': [{'message': {'content': text}, 'finish_reason': 'stop'}],
                                'usage': usage}
    return result


def stream_completion(usage_frames=()):
    result = response()
    result.__enter__.return_value = result
    lines = [{'choices': [{'delta': {'content': DRAFT}, 'finish_reason': None}]},
             {'choices': [{'delta': {}, 'finish_reason': 'stop'}]}, *usage_frames]
    result.iter_lines.return_value = iter([f'data: {json.dumps(line)}' for line in lines] + ['data: [DONE]'])
    return result


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.clock = SimpleNamespace(now=100.0)
        self.enterContext(patch.object(rate_limit, 'time', SimpleNamespace(monotonic=lambda: self.clock.now)))
        self.budget = rate_limit.ChatBudget()
        self.enterContext(rate_limit.use_budget(self.budget))
        pool = groq_keys.GroqKeyPool(['offline-one', 'offline-two', 'offline-three'])
        self.enterContext(patch.object(groq_keys, 'pool', return_value=pool))
        self.enterContext(patch.object(llm, 'time', SimpleNamespace(sleep=lambda _: None)))
        self.enterContext(patch.object(config, 'GROQ_MAX_RETRIES', 1))

    def test_estimate_counts_utf8_bytes_schema_and_output_cap(self):
        payload = llm._payload(MESSAGES, max_tokens=100, response_format={'type': 'json_object'})
        self.assertEqual(rate_limit.estimate_tokens(payload),
                         len('[{"role":"user","content":"café"}]'.encode('utf-8'))
                         + len('{"type":"json_object"}') + 512 + 100)

    def test_retry_waits_for_enough_token_expirations_and_rounds_up(self):
        with patch.object(config, 'API_TOKENS_PER_MINUTE', 1000):
            self.budget.reserve(200)
            self.clock.now = 105.1
            self.budget.reserve(500)
            self.clock.now = 141.2
            with self.assertRaises(rate_limit.RateLimitExceeded) as blocked:
                self.budget.reserve(600)
            self.assertEqual(blocked.exception.reason, 'shared_tokens')
            self.assertEqual(blocked.exception.retry_after_seconds, 24)
            self.clock.now = 165.1
            self.budget.reserve(600)

    def test_request_retry_uses_the_later_expiry_when_both_limits_apply(self):
        with (patch.object(config, 'API_REQUESTS_PER_MINUTE', 3),
              patch.object(config, 'API_DEMO_SESSION_REQUESTS_PER_MINUTE', 2)):
            self.budget.admit('B')
            self.clock.now = 110.0
            self.budget.admit('A')
            self.budget.admit('A')
            self.clock.now = 124.2
            for session, reason, wait in [('A', 'session_requests', 46), ('B', 'shared_requests', 36)]:
                with self.assertRaises(rate_limit.RateLimitExceeded) as blocked:
                    self.budget.admit(session)
                self.assertEqual((blocked.exception.reason, blocked.exception.retry_after_seconds), (reason, wait))

    def test_missing_usage_and_timeout_keep_the_original_estimate(self):
        estimate = rate_limit.estimate_tokens(llm._payload(MESSAGES))
        with (patch.object(config, 'API_TOKENS_PER_MINUTE', estimate * 2),
              patch.object(llm.HTTP, 'post', side_effect=[requests.ReadTimeout(), completion(DRAFT)]) as post):
            llm.generate(MESSAGES)
            self.assertEqual(post.call_count, 2)
            with self.assertRaises(rate_limit.RateLimitExceeded) as blocked:
                llm.generate(MESSAGES)
            self.assertEqual(blocked.exception.retry_after_seconds, 60)
            self.assertEqual(post.call_count, 2)

    def test_pre_inference_rejections_release_capacity_for_the_next_key(self):
        estimate = rate_limit.estimate_tokens(llm._payload(MESSAGES))
        with (patch.object(config, 'API_TOKENS_PER_MINUTE', estimate),
              patch.object(llm.HTTP, 'post', side_effect=[response(429), completion(DRAFT, {'total_tokens': 20}),
                                                         response(401), completion(DRAFT, {'total_tokens': 35})]) as post):
            llm.generate(MESSAGES)
            self.assertEqual([attempt.tokens for attempt in self.budget.attempts], [0, 20])
            self.clock.now += 60
            llm.generate(MESSAGES)
            self.assertEqual([attempt.tokens for attempt in self.budget.attempts], [0, 35])
            self.assertEqual(post.call_count, 4)

    def test_every_transient_attempt_must_fit_before_the_next_post(self):
        estimate = rate_limit.estimate_tokens(llm._payload(MESSAGES))
        with (patch.object(config, 'API_TOKENS_PER_MINUTE', estimate),
              patch.object(llm.HTTP, 'post', return_value=response(503)) as post):
            with self.assertRaises(rate_limit.RateLimitExceeded):
                llm.generate(MESSAGES)
            post.assert_called_once()

    def test_stream_retry_also_checks_capacity_before_posting(self):
        estimate = rate_limit.estimate_tokens(llm._payload(MESSAGES))
        broken = stream_completion()
        broken.iter_lines.side_effect = requests.ConnectionError()
        with (patch.object(config, 'API_TOKENS_PER_MINUTE', estimate),
              patch.object(llm.HTTP, 'post', return_value=broken) as post):
            with self.assertRaises(rate_limit.RateLimitExceeded):
                list(llm.stream(MESSAGES))
            post.assert_called_once()

    def test_stream_reconciles_both_usage_frame_formats(self):
        frames = [{'choices': [], 'usage': {'total_tokens': 30}},
                  {'choices': [], 'x_groq': {'usage': {'prompt_tokens': 25, 'completion_tokens': 5}}}]
        for frame in frames:
            with self.subTest(frame=frame), patch.object(llm.HTTP, 'post', return_value=stream_completion([frame])):
                stream = llm.stream(MESSAGES)
                self.assertEqual(next(stream), DRAFT)
                with self.assertRaises(StopIteration) as stopped:
                    next(stream)
                self.assertEqual(stopped.exception.value['total_tokens'], 30)
                self.assertEqual(self.budget.attempts[-1].tokens, 30)

    def test_failed_structured_output_can_still_report_inference_usage(self):
        failed = response(400, '{"error":{"code":"json_validate_failed"},"usage":{"total_tokens":90}}')
        with patch.object(llm.HTTP, 'post', return_value=failed), self.assertRaises(llm.LLMError):
            llm.generate(MESSAGES)
        self.assertEqual(self.budget.attempts[-1].tokens, 90)


class PublicDemoTests(unittest.TestCase):
    def setUp(self):
        for name, value in {'API_DEMO_MODE': True, 'API_PUBLIC_DEMO_MODE': True, 'API_ALLOWED_ORIGINS': (ORIGIN,),
                            'API_REQUESTS_PER_MINUTE': 30, 'API_TOKENS_PER_MINUTE': 60000,
                            'API_DEMO_SESSION_REQUESTS_PER_MINUTE': 6}.items():
            self.enterContext(patch.object(config, name, value))
        self.clock = SimpleNamespace(now=100.0)
        self.enterContext(patch.object(rate_limit, 'time', SimpleNamespace(monotonic=lambda: self.clock.now)))
        self.enterContext(patch.dict(api._principal_budgets, {}, clear=True))
        self.enterContext(patch.dict(api._demo_sessions, {}, clear=True))
        pool = groq_keys.GroqKeyPool(['offline-one', 'offline-two'])
        self.enterContext(patch.object(groq_keys, 'pool', return_value=pool))
        self.base = self.enterContext(api_server())
        self.first, _ = api._issue_demo_session('U-001')
        self.second, _ = api._issue_demo_session('U-001')

    def ask(self, token, *, stream=False):
        path = '/demo/query/stream' if stream else '/demo/query'
        return requests.post(self.base + path, json={'query': 'What changed in the settlement?'},
                             headers={'Origin': ORIGIN, 'Authorization': f'Bearer {token}'}, timeout=8)

    def assert_http_limit(self, result, reason, wait):
        self.assertEqual(result.status_code, 429)
        self.assertEqual(result.json()['error'], 'rate_limited')
        self.assertEqual(result.json()['reason'], reason)
        if wait is None:
            self.assertNotIn('retry_after_seconds', result.json())
            self.assertNotIn('Retry-After', result.headers)
        else:
            self.assertEqual(result.json()['retry_after_seconds'], wait)
            self.assertEqual(result.headers['Retry-After'], str(wait))
            self.assertEqual(result.headers['Access-Control-Expose-Headers'], 'Retry-After')
            self.assertEqual(result.headers['Access-Control-Allow-Origin'], ORIGIN)

    def prepare(self, principal, question, _history, _sellers, _top_k, request_id, cfg):
        usage = []
        plan, _ = query_plan.resolve(question, [], ['S001'], cfg, usage)
        source = context.Source('D', 'Policy', 'Settlement policy', 'S001', None,
                                evidence_ids=['EV-0123456789ab'])
        return SimpleNamespace(request_id=request_id, user=principal.user, question=question,
                               messages=MESSAGES, sources=[source], sellers=['S001'], stats={},
                               reranked=False, started=time.time(), context='Settlement terms changed.',
                               candidate_document_ids=['D'], security_trace={'intent_usage': usage},
                               coverage_sellers=[], portfolio_only=False, included_chunks=[], plan=plan), None

    def provider(self, _url, *, json, stream, **_):
        output_format = json.get('response_format', {}).get('type')
        if output_format == 'json_object':
            return completion('{"scope":"seller","seller_mode":"unspecified","source_types":[],"time_intent":"unspecified",'
                              '"history_indices":[],"reason":"Settlement question","subject":"other","source_coverage":"focused"}',
                              {'total_tokens': 200})
        if output_format == 'json_schema':
            return completion('{"unit_reviews":{"0":{"replacement":"Reviewed settlement answer.",'
                              '"evidence_indices":[0],"qualification":false,"reason":"Use verified wording"}},"additions":[]}',
                              {'total_tokens': 500})
        if stream:
            return stream_completion([{'choices': [], 'usage': {'total_tokens': 200}}])
        return completion(DRAFT, {'total_tokens': 200})

    def test_two_sessions_for_same_persona_complete_overlapping_chats(self):
        barrier = threading.Barrier(2)

        def overlap(*args, **kwargs):
            if kwargs['json'].get('response_format', {}).get('type') == 'json_object':
                barrier.wait(timeout=5)
            return self.provider(*args, **kwargs)

        with (patch.object(service, '_prepare', side_effect=self.prepare),
              patch.object(llm.HTTP, 'post', side_effect=overlap) as post,
              ThreadPoolExecutor(max_workers=2) as workers):
            buffered = workers.submit(self.ask, self.first)
            streamed = workers.submit(self.ask, self.second, stream=True)
            results = [buffered.result(), streamed.result()]
        for result in results:
            self.assertEqual(result.status_code, 200)
            self.assertIn(REVIEWED, result.text)
            self.assertNotIn(DRAFT, result.text)
        self.assertEqual(post.call_count, 6)
        self.assertEqual(sum(attempt.tokens for attempt in api._principal_budgets['demo:public'].attempts), 1800)

    def test_session_limit_leaves_room_until_both_hit_the_shared_request_limit(self):
        result = service.AnswerResponse('id', 'U-001', 'query', 'answer', True)
        with (patch.object(config, 'API_REQUESTS_PER_MINUTE', 7),
              patch.object(service, 'answer_query', return_value=result) as answer):
            for _ in range(6):
                self.assertEqual(self.ask(self.first).status_code, 200)
            self.clock.now = 148.1
            self.assert_http_limit(self.ask(self.first), 'session_requests', 12)
            self.assertEqual(self.ask(self.second).status_code, 200)
            for token in (self.first, self.second):
                self.assert_http_limit(self.ask(token, stream=True), 'shared_requests', 12)
            self.clock.now = 160.0
            self.assertEqual(self.ask(self.first).status_code, 200)
        self.assertEqual(answer.call_count, 8)

    def test_shared_token_limit_can_block_planning_before_stream_opens(self):
        budget = api._charge_budget(SimpleNamespace(subject='demo:public'))
        budget.reserve(60000)
        self.clock.now = 149.9
        with (patch.object(service, '_prepare', side_effect=self.prepare),
              patch.object(llm.HTTP, 'post') as post):
            for token in (self.first, self.second):
                self.assert_http_limit(self.ask(token, stream=True), 'shared_tokens', 11)
        post.assert_not_called()

    def test_oversized_planning_call_offers_to_narrow_the_question(self):
        with (patch.object(config, 'API_TOKENS_PER_MINUTE', 600),
              patch.object(service, '_prepare', side_effect=self.prepare),
              patch.object(llm.HTTP, 'post') as post):
            result = self.ask(self.first, stream=True)
        self.assert_http_limit(result, 'request_too_large', None)
        self.assertIn('Narrow your question', result.json()['message'])
        post.assert_not_called()

    def test_verification_blocked_after_drafting_sends_only_terminal_error(self):
        budget = api._charge_budget(SimpleNamespace(subject='demo:public'))
        budget.reserve(55000)
        self.clock.now = 145.5
        with (patch.object(service, '_prepare', side_effect=self.prepare),
              patch.object(llm.HTTP, 'post', side_effect=self.provider) as post):
            result = self.ask(self.first, stream=True)
        self.assertEqual(result.status_code, 200)
        events = [json.loads(line[6:]) for line in result.text.splitlines() if line.startswith('data: ')]
        self.assertEqual([event['type'] for event in events], ['meta', 'error'])
        self.assertEqual(events[-1]['error'], 'rate_limited')
        self.assertEqual(events[-1]['reason'], 'shared_tokens')
        self.assertEqual(events[-1]['retry_after_seconds'], 15)
        self.assertNotIn(DRAFT, result.text)
        self.assertEqual(post.call_count, 2)


if __name__ == '__main__':
    unittest.main()
