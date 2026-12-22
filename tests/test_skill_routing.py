"""Routing requires current intent, not self-description or unrelated history."""

import json
from pathlib import Path

import pytest

from mira_engine.agent.base_loop import BaseAgentLoop
from mira_engine.agent.research_loop import ResearchAgentLoop
from mira_engine.agent.skills import SkillsLoader
from mira_engine.bus.events import InboundMessage
from mira_engine.bus.queue import MessageBus
from mira_engine.config.schema import ChannelsConfig
from mira_engine.providers.base import LLMProvider, LLMResponse


def make_loader(tmp_path):
    contents = {
        "sheet-helper": ('spreadsheet table workbook formula', ['spreadsheet', 'table', 'workbook', 'formula']),
        "scan-helper": ('tomography volumetric reconstruction', ['ct', 'mri']),
    }
    for name, (description, aliases) in contents.items():
        path = tmp_path / 'skills' / name / 'SKILL.md'
        path.parent.mkdir(parents=True)
        path.write_text(f'---\nname: {name}\ndescription: {description}\naliases: {json.dumps(aliases)}\n---\n{name} instructions\n')
    return SkillsLoader(tmp_path, builtin_skills_dir=None)


def test_self_description_is_not_query_evidence(tmp_path):
    loader = make_loader(tmp_path)
    assert loader.suggest_skills('unrelatedquasar') == []
    assert loader.suggest_skills('spreadsheet') == ['sheet-helper']


@pytest.mark.parametrize('query', ['unrelatedquasar', 'previous weather report', '之前天气怎么样', '不要继续旧任务', 'Do not continue the last task', 'resume.pdf'])
def test_history_requires_affirmative_continuation(tmp_path, query):
    loader = make_loader(tmp_path)
    assert loader.suggest_skills(query, recent=['sheet-helper']) == []


@pytest.mark.parametrize('query', ['继续之前的任务', '请接着处理', 'Please continue', 'resume the previous task'])
def test_explicit_continuation_preserves_recent_skill(tmp_path, query):
    loader = make_loader(tmp_path)
    assert loader.suggest_skills(query, recent=['sheet-helper']) == ['sheet-helper']


def test_short_aliases_do_not_match_inside_unrelated_words(tmp_path):
    loader = make_loader(tmp_path)
    assert loader.suggest_skills('introduction') == []  # "ct" is not a CT request.
    assert loader.suggest_skills('CT') == ['scan-helper']


def test_installation_path_is_not_routing_intent(tmp_path):
    loader = make_loader(tmp_path / 'unrelatedquasar')
    assert loader.suggest_skills('unrelatedquasar') == []


class CapturingProvider(LLMProvider):
    def __init__(self):
        self.messages = []

    def get_default_model(self):
        return 'dummy/routing'

    async def chat(self, **kwargs):
        self.messages.append(kwargs['messages'])
        return LLMResponse(content='Done')


@pytest.mark.parametrize('loop_class', [BaseAgentLoop, ResearchAgentLoop])
@pytest.mark.parametrize('query,manual,hinted,expected', [
    ('unrelatedquasar', False, [], []),
    ('继续之前的任务', False, ['sheet-helper'], []),
    ('unrelatedquasar', True, [], ['sheet-helper']),
    ('CT', False, ['scan-helper'], []),
])
async def test_routing_hints_and_manual_selection_loads_once(tmp_path, monkeypatch, loop_class, query, manual, hinted, expected):
    monkeypatch.setenv('MIRA_HOME', str(tmp_path / 'home'))
    loader = make_loader(tmp_path)
    provider = CapturingProvider()
    loop = loop_class(bus=MessageBus(), provider=provider, workspace=tmp_path,
                      model='dummy/routing', channels_config=ChannelsConfig())
    loop.context.skills = loader
    loop.sessions.get_or_create('ui:chat').metadata['_recent_skills'] = ['sheet-helper']
    loaded = []

    async def audit(details):
        if details.get('loaded'):
            loaded.append(details['skill_name'])

    await loop._process_message(InboundMessage(channel='ui', sender_id='u', chat_id='chat', content=query,
        metadata={'run_mode': 'manual', **({'selected_skill_ids': ['sheet-helper']} if manual else {})}), audit_hook=audit)
    assert loaded == expected
    messages = provider.messages[0]
    system = messages[0]['content']
    # Skill bodies never ride in the system prompt; the listing names them.
    assert 'sheet-helper instructions' not in system and 'scan-helper instructions' not in system
    assert '- sheet-helper: spreadsheet table workbook formula' in system
    user = next(m for m in messages if m['role'] == 'user')
    assert ('Possibly Relevant Skills: ' + ', '.join(hinted) in user['content']) == bool(hinted)
    tool_results = [m['content'] for m in messages if m['role'] == 'tool' and m.get('name') == 'skill']
    assert [r for r in tool_results if 'sheet-helper instructions' in r] == (
        [tool_results[0]] if expected else []
    )
    session = loop.sessions.get_or_create('ui:chat')
    assert session.metadata['_recent_skills'] == expected
    assert session.metadata.get('_invoked_skills', []) == expected
    # The follow-up turn sees the earlier load in history instead of loading it again.
    loaded.clear()
    await loop._process_message(InboundMessage(channel='ui', sender_id='u', chat_id='chat', content='继续之前的任务',
        metadata={'run_mode': 'manual', **({'selected_skill_ids': ['sheet-helper']} if manual else {})}), audit_hook=audit)
    assert loaded == []
    followup = provider.messages[1]
    bodies = [m['content'] for m in followup if m['role'] == 'tool' and 'sheet-helper instructions' in str(m['content'])]
    assert len(bodies) == (1 if expected else 0)
    assert 'sheet-helper instructions' not in followup[0]['content']


def test_real_catalog_no_unrelated_matches_and_relevant_skills_still_route(tmp_path):
    import mira_engine.agent.skills as skills

    # Explicit directory disables external plugin discovery for a reproducible catalog.
    loader = SkillsLoader(tmp_path, builtin_skills_dir=Path(str(skills.BUILTIN_SKILLS_DIR)))
    for query in ['unrelatedquasar', '你好', '自我介绍', '请简单介绍一下你自己', 'Introduce yourself briefly']:
        assert loader.suggest_skills(query) == []
    for query, expected in [('Create a spreadsheet', 'xlsx'), ('systematic review', 'literature-review'),
                            ('Run ANOVA', 'statistical-analysis'), ('MRI MONAI', 'medical-image-analysis')]:
        assert expected in loader.suggest_skills(query)
    assert loader.suggest_skills('Create a spreadsheet') == ['xlsx']
    # Nothing builtin rides in every prompt; memory guidance loads on demand.
    assert loader.get_always_skills() == []
    assert '- memory: ' in loader.build_skills_listing()


def test_grammatical_words_alone_are_not_task_evidence(tmp_path):
    loader = make_loader(tmp_path)
    assert loader._score_skill_match(query_lc='a greeting with kindness',
        query_tokens=loader._tokenize('a greeting with kindness'), skill_name='sheet-helper',
        skill_text='a spreadsheet with formulas') == 0


@pytest.mark.parametrize('loop_class', [BaseAgentLoop, ResearchAgentLoop])
@pytest.mark.parametrize('boundary', ['compaction', 'window'])
async def test_task_scoped_skill_recovery_and_topic_switch(tmp_path, monkeypatch, loop_class, boundary):
    monkeypatch.setenv('MIRA_HOME', str(tmp_path / 'home'))
    provider = CapturingProvider()
    loop = loop_class(bus=MessageBus(), provider=provider, workspace=tmp_path,
                      model='dummy/routing', channels_config=ChannelsConfig())
    loop.context.skills = make_loader(tmp_path)
    session = loop.sessions.get_or_create('ui:chat')
    loads = []

    async def audit(details):
        if details.get('loaded'):
            loads.append((details['skill_name'], details['source']))

    async def turn(text, expected, **meta):
        await loop._process_message(InboundMessage(
            channel='ui', sender_id='u', chat_id='chat', content=text,
            metadata={'run_mode': 'manual', **meta},
        ), audit_hook=audit)
        request = provider.messages[-1]
        assert 'scan-helper instructions' not in request[0]['content']
        assert sum('scan-helper instructions' in str(m.get('content')) for m in request) == expected

    await turn('Segment MRI', 1, selected_skill_ids=['scan-helper'])
    await turn('继续之前的任务', 1)
    assert loads == [('scan-helper', 'manual')]
    if boundary == 'compaction':
        session.last_consolidated = len(session.messages)
    else:
        loop.memory_window = 2
        loop._consolidating.add('ui:chat')
    await turn('继续', 1)
    loop.memory_window = 100
    await turn('please continue', 1)
    assert loads == [('scan-helper', 'manual'), ('scan-helper', 'recent')]
    await turn('翻译会议通知', 0)
    assert session.metadata['_recent_skills'] == []
    # Original results remain available for transcript replay.
    assert sum('scan-helper instructions' in str(m.get('content')) for m in session.messages) == 2
    session.last_consolidated = len(session.messages)
    await turn('帮我算 15 + 26', 0)
    await turn('继续', 0)
    assert len(loads) == 2
    await turn('重新执行分割', 1, selected_skill_ids=['scan-helper'])
    assert loads[-1] == ('scan-helper', 'manual')
    assert len(provider.messages) == 8


@pytest.mark.parametrize('loop_class', [BaseAgentLoop, ResearchAgentLoop])
async def test_background_message_does_not_inherit_an_old_skill(tmp_path, monkeypatch, loop_class):
    monkeypatch.setenv('MIRA_HOME', str(tmp_path / 'home'))
    provider = CapturingProvider()
    loop = loop_class(bus=MessageBus(), provider=provider, workspace=tmp_path,
                      model='dummy/routing', channels_config=ChannelsConfig())
    loop.context.skills = make_loader(tmp_path)
    session = loop.sessions.get_or_create('ui:chat')
    session.metadata['_invoked_skills'] = ['scan-helper']
    await loop._process_message(InboundMessage(
        channel='system', sender_id='worker', chat_id='ui:chat', content='Background search finished',
    ))
    assert 'scan-helper instructions' not in str(provider.messages[-1])
