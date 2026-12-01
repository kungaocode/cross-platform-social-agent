import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from social_bot.agent_memory import AgentMemory
from social_bot.memory import tokens
from social_bot.memory_vectors import VECTOR_FORMAT
from social_bot.modules.memory_recall import MemoryRecallModule
from social_bot.settings import AppSettings, DeepSeekSettings, RuntimeSettings, ScopeSettings, WeChatSettings
from social_bot.service import BotService
from social_bot.store import ConversationStore


QUERY = '休闲旅行时偏爱哪种交通方式？'
PARAPHRASE = '出门度假总想坐列车'


def embed_fixture(texts):
    relevant = ('列车', '交通方式', '我的偏好')
    return [(1.0, 0.0) + (0.0,) * (VECTOR_FORMAT.size // 4 - 2)
            if any(word in text for word in relevant)
            else (0.0, 1.0) + (0.0,) * (VECTOR_FORMAT.size // 4 - 2)
            for text in texts]


class MemoryVectorTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.local = Path(root.name) / 'local.sqlite3'
        self.shared = Path(root.name) / 'shared.sqlite3'
        self.hub = AgentMemory(self.shared, vector_enabled=True)
        self.addCleanup(self.hub.close)
        embedder = patch('social_bot.memory_vectors.encode_texts', side_effect=embed_fixture)
        self.embed = embedder.start()
        self.addCleanup(embedder.stop)

    def event(self, index, content, *, tier='long', channel='private', sender='owner', age=0):
        return dict(event_key=f'fixture:{index}', source_id='wechat', source_row=index,
                    source_session=f'wechat:{channel}:{sender}', platform='wechat', account='default',
                    channel=channel, sender_id=sender, sender_name=sender, role='user', content=content,
                    tier=tier, created_at=time.time() - age * 86400)

    def test_backfill_combines_channels_and_counts_each_event_once(self):
        original = AgentMemory(self.shared)
        self.addCleanup(original.close)
        original.publish([self.event(1, PARAPHRASE), self.event(2, '交通方式指南'),
                          self.event(3, '[图片数据省略]'), self.event(4, '晚餐喝牛奶')])
        self.assertFalse(tokens(PARAPHRASE) & tokens(QUERY))
        self.assertEqual([item['content'] for item in original.recall(QUERY)['memories']], ['交通方式指南'])
        self.assertEqual(self.hub.stats()['vectors']['pending_events'], 4)

        self.assertEqual(self.hub.index_vectors(), 4)
        self.assertEqual(self.hub.index_vectors(), 0)
        report = self.hub.stats()['vectors']
        self.assertEqual((report['indexed_events'], report['skipped_events'], report['pending_events']), (3, 1, 0))
        result = self.hub.recall(QUERY)
        self.assertEqual([item['content'] for item in result['memories']], ['交通方式指南', PARAPHRASE])
        self.assertTrue(all(item['repeats'] == 1 for item in result['memories']))

    def test_semantic_candidates_respect_source_identity_and_time_filters(self):
        self.hub.publish([
            self.event(1, '私聊列车行程'),
            self.event(2, '公开列车介绍', channel='comment', sender='other'),
            self.event(3, '这轮列车原话', channel='group', sender='room'),
            self.event(4, '明天搭乘列车', tier='core', age=4),
            self.event(5, '列车闲聊', tier='recent'),
        ])
        self.hub.index_vectors()
        current = dict(channel='group', source_id='wechat', source_session='wechat:group:room',
                       exclude_event_key='fixture:3')
        hint = MemoryRecallModule(self.hub, current=current).recall(QUERY)['memory_hint']
        self.assertIn('公开列车介绍', hint)
        self.assertNotIn('私聊列车行程', hint)
        self.assertNotIn('这轮列车原话', hint)

        module = MemoryRecallModule(self.hub, current=dict(platform='wechat', account='default', sender_id='owner'))
        hint = module.recall('我的偏好', time_range='long_term')['memory_hint']
        self.assertIn('私聊列车行程', hint)
        self.assertNotIn('公开列车介绍', hint)
        self.assertNotIn('明天搭乘列车', hint)
        self.assertNotIn('列车闲聊', hint)

    def test_chat_context_uses_the_matching_passage_and_falls_back_if_model_fails(self):
        class Client:
            def complete(self, messages):
                self.messages = messages
                return 'ok'

        client = Client()
        bot = BotService(AppSettings(api_key='unused', deepseek=DeepSeekSettings(), wechat=WeChatSettings(),
            scope=ScopeSettings(private_users=frozenset({'owner'})),
            runtime=RuntimeSettings(database_path=str(self.local), agent_memory_enabled=True,
                                    agent_memory_path=str(self.shared), agent_memory_vector_enabled=True,
                                    max_context_messages=1, cooldown_seconds=0)), client)
        self.addCleanup(bot.close)
        session = 'qq:private:owner'
        bot.store.add(session, 'user', '请记住：' + '先前的背景记录。' * 40 + PARAPHRASE, 'old', sender_id='owner')
        bot.store.add(session, 'user', '隔了一轮的问候', 'next', sender_id='owner')
        self.hub.index_vectors()
        message = dict(platform='qq', chat_type='private', sender_id='owner', chat_id='owner',
                       text=QUERY, message_id='query')
        self.assertTrue(bot.handle(message)['accepted'])
        hint = next(item['content'] for item in client.messages if '【本轮共享记忆提示】' in item['content'])
        self.assertIn(PARAPHRASE, hint)

        self.embed.side_effect = OSError('model unavailable')
        with self.assertLogs('social_bot.agent_memory', level='WARNING'):
            result = bot.store.memory_retriever(session).recall('列车')
        self.assertIn(PARAPHRASE, result['memory_hint'])
        self.assertEqual(result['vector_candidates'], 0)

    def test_video_recall_keeps_provenance_with_a_semantic_passage(self):
        evidence = dict(title='周末见闻', url='https://example.invalid/video', text='早上的画面。' * 40 + PARAPHRASE,
                        coverage_start_seconds=10, coverage_end_seconds=20, analysis_verified=True)
        event = self.event(1, json.dumps(evidence, ensure_ascii=False), channel='video')
        event['role'] = 'assistant'
        self.hub.publish([event])
        self.hub.index_vectors()

        module = MemoryRecallModule(self.hub, current=dict(channel='comment'))
        hint = module.recall(QUERY, time_range='long_term')['memory_hint']
        self.assertIn(PARAPHRASE, hint)
        self.assertIn(evidence['url'], hint)
        self.assertIn('覆盖10～20秒', hint)

    def test_forget_purges_vectors_and_cannot_race_with_backfill(self):
        store = ConversationStore(self.local, agent_memory_path=self.shared)
        self.addCleanup(store.close)
        session = 'wechat:private:owner'
        store.add(session, 'user', PARAPHRASE, 'one', sender_id='owner')
        self.hub.index_vectors()
        store.add(session, 'user', '下次仍然坐列车', 'two', sender_id='owner')

        def forget_while_encoding(texts):
            store.clear(session)
            return embed_fixture(texts)

        self.embed.side_effect = forget_while_encoding
        self.assertEqual(self.hub.index_vectors(), 1)
        with self.hub._lock:
            self.assertEqual(self.hub._connect().execute('SELECT COUNT(*) FROM agent_vectors').fetchone()[0], 0)
        self.assertEqual(self.hub.stats()['events'], 0)

    def test_background_retry_indexes_new_events(self):
        store = ConversationStore(self.local, agent_memory_path=self.shared, agent_memory_vector_enabled=True)
        self.addCleanup(store.close)
        store.stop_agent_retry()
        store.add('wechat:private:owner', 'user', PARAPHRASE, 'one', sender_id='owner')
        indexed = threading.Event()
        index_vectors = store.agent_memory.index_vectors

        def index_and_signal():
            index_vectors()
            indexed.set()

        with patch.object(store.agent_memory, 'index_vectors', side_effect=index_and_signal):
            store.start_agent_retry(.01)
            try:
                self.assertTrue(indexed.wait(3))
            finally:
                store.stop_agent_retry()
        self.assertIn(PARAPHRASE, store.memory_retriever('wechat:private:owner').recall(QUERY)['memory_hint'])
