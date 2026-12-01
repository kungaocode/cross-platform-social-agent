import hashlib
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from social_bot.agent_memory import AgentMemory
from social_bot.memory_health import check_memory
from social_bot.memory_retention import GIB
from social_bot.memory_vectors import VECTOR_FORMAT
from social_bot.settings import RuntimeSettings
from social_bot.store import ConversationStore


LIMIT = 512 * 1024


def transient_text(number):
    words = [hashlib.sha1(f'{number}-{column}'.encode()).hexdigest()[:8] for column in range(34)]
    return '昨天试发的一批占位消息 ' + ' '.join(words)


class MemoryCapacityTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.shared = self.root / 'shared.sqlite3'

    def event(self, number, content, *, age=0, channel='private', sender='owner'):
        return dict(event_key=f'fixture:{number}', source_id='wechat', source_row=number,
                    source_session=f'wechat:{channel}:thread', platform='wechat', account='default',
                    channel=channel, sender_id=sender, sender_name=sender, role='user',
                    content=content, created_at=time.time() - age * 86400)

    def fill(self, hub):
        for index in range(10, 190):
            hub.publish([self.event(index, transient_text(index), age=40)])

    def test_pressure_archives_old_memories_and_promotes_stable_recent_facts(self):
        hub = AgentMemory(self.shared, max_gib=LIMIT / GIB)
        self.addCleanup(hub.close)
        old_preference = '我喜欢香橙果茶。' * 500
        default_rule = '冷储备份默认保留三份。'
        alias = '顾青禾可以叫青禾。'
        hub.publish([self.event(1, old_preference, age=120), self.event(2, default_rule),
                     self.event(3, alias), self.event(4, '请记住：项目名称是晴川'),
                     self.event(5, '贺松川可以叫松川。')])
        with hub._lock, hub._connect() as db:
            db.execute("""UPDATE agent_events SET retention=NULL,tier='recent',importance=.35
                WHERE event_key='fixture:5'""")
        self.assertEqual(hub.recall('冷储备份')['memories'][0]['tier'], 'recent')
        self.assertEqual(hub.recall('青禾')['memories'][0]['tier'], 'long')
        self.fill(hub)

        report = hub.stats()
        self.assertEqual(report['integrity'], 'ok')
        self.assertEqual(report['storage']['limit_bytes'], LIMIT)
        self.assertLessEqual(report['storage']['allocated_bytes'], LIMIT)
        self.assertGreater(report['storage']['compressed_events'], 0)
        self.assertGreater(report['storage']['pruned_events'], 0)
        self.assertEqual(hub.recall('晴川')['memories'][0]['tier'], 'core')
        self.assertEqual(hub.recall('冷储备份')['memories'][0]['tier'], 'long')
        self.assertEqual(hub.recall('青禾')['memories'][0]['content'], alias)
        self.assertEqual(hub.recall('松川')['memories'][0]['tier'], 'long')
        self.assertEqual(hub.recall('香橙果茶', max_chars=20000)['memories'][0]['content'], old_preference)
        hub.close()

        semantic_hub = AgentMemory(self.shared, vector_enabled=True)
        self.addCleanup(semantic_hub.close)
        dimension = VECTOR_FORMAT.size // 4

        def embed(texts):
            vectors = []
            for text in texts:
                matches = '香橙果茶' in text or '水果饮品' in text
                vectors.append((float(matches), float(not matches)) + (0.0,) * (dimension - 2))
            return vectors

        with patch('social_bot.memory_vectors.encode_texts', side_effect=embed):
            while semantic_hub.index_vectors():
                pass
            result = semantic_hub.recall('偏爱哪种水果饮品', max_chars=20000)
        self.assertEqual(result['memories'][0]['content'], old_preference)
        self.assertGreater(result['vector_candidates'], 0)

    def test_consolidation_preserves_conversation_and_author_scope_and_blocks_replay(self):
        hub = AgentMemory(self.shared, max_gib=LIMIT / GIB)
        self.addCleanup(hub.close)
        fact = '我习惯使用竹制茶勺'
        removed = self.event(1, fact, age=2)
        hub.publish([removed, self.event(2, fact), self.event(3, fact, channel='group'),
                     self.event(4, fact, sender='another-user')])
        self.fill(hub)

        with hub._lock:
            rows = hub._connect().execute("""SELECT event_key,observations FROM agent_events
                WHERE event_key IN ('fixture:1','fixture:2','fixture:3','fixture:4') ORDER BY event_key""").fetchall()
        self.assertEqual(rows, [('fixture:2', 2), ('fixture:3', 1), ('fixture:4', 1)])

        hub.publish([removed, dict(op='delivery', target_key=removed['event_key'], state='sent')])
        with hub._lock:
            db = hub._connect()
            self.assertIsNone(db.execute("SELECT 1 FROM agent_events WHERE event_key='fixture:1'").fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM agent_deliveries WHERE event_key='fixture:1'").fetchone())
        hub.publish([dict(op='forget', source_id='wechat', source_session='wechat:private:thread', upto_row_id=4)])
        result = hub.recall('竹制茶勺')['memories']
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]['sources'][0]['channel'], 'group')

    def test_platform_outbox_uses_configured_limit_and_health_accepts_pruned_events(self):
        primary = self.root / 'wechat.sqlite3'
        runtime = RuntimeSettings(database_path=str(primary), agent_memory_enabled=True,
                                  agent_memory_path=str(self.shared), agent_memory_max_gib=LIMIT / GIB,
                                  agent_memory_retry_seconds=0)
        store = ConversationStore.from_runtime(runtime)
        self.addCleanup(store.close)
        session = 'wechat:private:owner'
        for number in range(180):
            store.enqueue(session, 'user', transient_text(number), str(number), sender_id='owner')
        store.drain()

        config = self.root / 'config.json'
        config.write_text(json.dumps(dict(runtime=dict(agent_memory_enabled=True, database_path=str(primary),
                                                       agent_memory_path=str(self.shared)))), encoding='utf-8')
        stats = store.agent_memory.stats()
        report = check_memory(config)
        self.assertGreater(stats['storage']['pruned_events'], 0)
        self.assertLessEqual(stats['storage']['allocated_bytes'], LIMIT)
        self.assertTrue(report['ok'])
        self.assertEqual(report['sources'][0]['messages'], 180)
        self.assertEqual(report['sources'][0]['agent_outbox'], {'done': 180})
        self.assertEqual(report['sources'][0]['missing_shared_events'], 0)

    def test_full_store_keeps_core_evidence_and_pending_intake(self):
        store = ConversationStore(self.root / 'local.sqlite3', agent_memory_path=self.shared,
                                  agent_memory_max_gib=LIMIT / GIB)
        self.addCleanup(store.close)
        for number in range(180):
            store.enqueue('wechat:private:owner', 'user',
                          '请记住：保留这条验证资料 ' + transient_text(number), str(number), sender_id='owner')
        with self.assertLogs('social_bot.agent_replica', level='WARNING'):
            store.drain()
        stats = store.memory_stats()
        shared = stats['shared_agent']
        self.assertEqual(stats['inbox'], {'done': 180})
        self.assertGreater(shared['outbox_pending'], 0)
        self.assertGreater(shared['events'], 0)
        self.assertEqual(shared['tiers'], {'core': shared['events']})
        self.assertEqual(shared['storage']['pruned_events'], 0)
        self.assertLessEqual(shared['storage']['allocated_bytes'], LIMIT)
