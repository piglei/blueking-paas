# TencentBlueKing is pleased to support the open source community by making
# 蓝鲸智云 - PaaS 平台 (BlueKing - PaaS System) available.
# Copyright (C) Tencent. All rights reserved.
# Licensed under the MIT License (the "License"); you may not use this file except
# in compliance with the License. You may obtain a copy of the License at
#
#     http://opensource.org/licenses/MIT
#
# Unless required by applicable law or agreed to in writing, software distributed under
# the License is distributed on an "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND,
# either express or implied. See the License for the specific language governing permissions and
# limitations under the License.
#
# We undertake not to change the open source license (MIT license) applicable
# to the current version of the project delivered to anyone in the future.

"""判断建项目首条 prompt 是否仍待客户端补发的单元测试。"""

from __future__ import annotations

import asyncio

import attrs
import pytest
from asgiref.sync import sync_to_async
from django.utils import timezone

from app_spark_api.agent.conversations import initial_prompt, services
from app_spark_api.agent.conversations.exceptions import InitialPromptAlreadySentError
from app_spark_api.agent.conversations.lifecycle import start
from app_spark_api.agent.conversations.models import Conversation, ConversationUserMessage
from app_spark_api.core.projects.models import Project
from tests.agent.conversations.support import HANDLE, HEALTH, FakeClient, FakeProvider, FakeRun, install_fake_provider

# get_state / aget_pending_initial_prompt 通过异步 ORM 读库（独立线程与连接），需要真实提交事务。
pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def provider(monkeypatch) -> FakeProvider:
    return install_fake_provider(monkeypatch)


async def test_pending_initial_prompt_is_exposed_for_an_empty_live_first_conversation(provider, bk_user):
    """从一句话建的项目，在首轮尚未发出前，1 号活跃空会话返回 pending_initial_prompt 供刷新恢复。"""
    provider.handle = None
    project = await Project.objects.acreate(
        id="prompt-init",
        name="prompt-init",
        initial_prompt="做一个番茄钟小工具",
        creator=bk_user,
        owner=bk_user,
        tenant_id=bk_user.tenant_id,
    )
    first = await services.create_conversation(project, owner=bk_user.pk)

    state = await services.get_state(first)
    assert state.pending_initial_prompt == "做一个番茄钟小工具"

    # 未预加载 project 外键的裸 Conversation 实例在 async 上下文中同样能安全读取。
    bare_first = await Conversation.objects.aget(pk=first.pk)
    assert (await services.get_state(bare_first)).pending_initial_prompt == "做一个番茄钟小工具"

    # Runtime 已经起着但空闲（例如 preview 预热），没有运行过轮次时仍保留 pending_initial_prompt。
    provider.handle = HANDLE
    FakeClient.answer = attrs.evolve(HEALTH, running=False, replication_pending=False)
    assert (await services.get_state(first)).pending_initial_prompt == "做一个番茄钟小工具"

    # 正在跑、还在回写、或已有事件游标时都不再返回，防止客户端重复补发。
    FakeClient.answer = attrs.evolve(HEALTH, running=True, replication_pending=False)
    assert (await services.get_state(first)).pending_initial_prompt is None

    FakeClient.answer = attrs.evolve(HEALTH, running=False, replication_pending=True)
    assert (await services.get_state(first)).pending_initial_prompt is None

    assert await initial_prompt.aget_pending_initial_prompt(first, attrs.evolve(state, ui_event_seq=1)) is None

    # 写入用户消息后彻底失效。
    provider.handle = None
    await ConversationUserMessage.objects.acreate(
        conversation=first,
        content="做一个番茄钟小工具",
        run_id="run-1",
        owner=bk_user.pk,
        tenant_id=bk_user.tenant_id,
    )
    assert (await services.get_state(first)).pending_initial_prompt is None


async def test_pending_initial_prompt_is_absent_for_closed_or_subsequent_conversations(provider, bk_user):
    """手动建的项目、已归档的 1 号会话，以及后续新开的 2 号会话都不返回 pending_initial_prompt。"""
    provider.handle = None
    manual_project = await Project.objects.acreate(
        id="manual-init",
        name="Manual",
        creator=bk_user,
        owner=bk_user,
        tenant_id=bk_user.tenant_id,
    )
    manual_conv = await services.create_conversation(manual_project, owner=bk_user.pk)
    assert (await services.get_state(manual_conv)).pending_initial_prompt is None

    prompt_project = await Project.objects.acreate(
        id="prompt-closed",
        name="prompt-closed",
        initial_prompt="做一个抽奖工具",
        creator=bk_user,
        owner=bk_user,
        tenant_id=bk_user.tenant_id,
    )
    first = await services.create_conversation(prompt_project, owner=bk_user.pk)
    closed_at = timezone.now()
    await Conversation.objects.filter(pk=first.pk).aupdate(closed_at=closed_at)
    first.closed_at = closed_at
    assert (await services.get_state(first)).pending_initial_prompt is None

    second = await services.create_conversation(prompt_project, owner=bk_user.pk)
    assert second.number == 2
    assert (await services.get_state(second)).pending_initial_prompt is None


async def test_only_if_empty_rejects_second_initial_prompt_under_row_lock(bk_user):
    """create_for_conversation(only_if_empty=True) 仅允许在空会话里写入首条用户输入。"""
    project = await Project.objects.acreate(
        id="prompt-lock",
        name="prompt-lock",
        initial_prompt="做一个番茄钟小工具",
        creator=bk_user,
        owner=bk_user,
        tenant_id=bk_user.tenant_id,
    )
    conversation = await services.create_conversation(project, owner=bk_user.pk)

    first_msg = await sync_to_async(ConversationUserMessage.objects.create_for_conversation)(
        conversation,
        content="做一个番茄钟小工具",
        run_id="run-1",
        only_if_empty=True,
    )
    assert first_msg.run_id == "run-1"

    with pytest.raises(InitialPromptAlreadySentError):
        await sync_to_async(ConversationUserMessage.objects.create_for_conversation)(
            conversation,
            content="做一个番茄钟小工具",
            run_id="run-2",
            only_if_empty=True,
        )

    assert await ConversationUserMessage.objects.filter(conversation=conversation).acount() == 1


async def test_concurrent_initial_prompt_runs_only_submit_once(bk_user, monkeypatch):
    """多次刷新导致两个 is_initial_prompt=True 请求并发越过拉起阶段时，只有一个能提交给 Runtime。"""
    project = await Project.objects.acreate(
        id="prompt-race",
        name="prompt-race",
        initial_prompt="告诉我《出师表》的第一句",
        creator=bk_user,
        owner=bk_user,
        tenant_id=bk_user.tenant_id,
    )
    conversation = await services.create_conversation(project, owner=bk_user.pk)

    started_run_ids: list[str] = []

    class StartingClient(FakeClient):
        async def start_run(self, *, run_id: str, **_kwargs) -> FakeRun:
            started_run_ids.append(run_id)
            run = FakeRun([])
            run.run_id = run_id
            return run

    client = StartingClient(HANDLE)
    both_entered = asyncio.Event()
    entered_count = 0

    async def fake_open_resumed_client(_conversation, _credential):
        nonlocal entered_count
        entered_count += 1
        if entered_count == 2:
            both_entered.set()
        await both_entered.wait()
        return client, HEALTH

    monkeypatch.setattr(start, "_open_resumed_client", fake_open_resumed_client)

    results = await asyncio.gather(
        start.start_run(conversation, content="告诉我《出师表》的第一句", is_initial_prompt=True),
        start.start_run(conversation, content="告诉我《出师表》的第一句", is_initial_prompt=True),
        return_exceptions=True,
    )

    errors = [item for item in results if isinstance(item, BaseException)]
    succeeded = [item for item in results if not isinstance(item, BaseException)]
    assert len(succeeded) == 1
    assert len(errors) == 1
    assert isinstance(errors[0], InitialPromptAlreadySentError)
    assert len(started_run_ids) == 1
    assert await ConversationUserMessage.objects.filter(conversation=conversation).acount() == 1
