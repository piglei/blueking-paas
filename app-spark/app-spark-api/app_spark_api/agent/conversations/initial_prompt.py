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

"""「从一句话创建项目」后的首条 prompt 恢复判断。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app_spark_api.agent.conversations.models import ConversationUserMessage
from app_spark_api.core.projects.models import Project

if TYPE_CHECKING:
    from app_spark_api.agent.conversations.models import Conversation
    from app_spark_api.agent.conversations.services import ConversationState


async def aget_pending_initial_prompt(
    conversation: Conversation,
    state: ConversationState,
) -> str | None:
    """返回建项目时留底但尚未发出的首条 prompt，已发出或不适用时返回 ``None``。

    用于前端刷新页面后自动补发首轮对话。以下条件全部满足才认为首句尚未发出：
    - 当前是活跃的 1 号会话（已归档或后续新开的会话都不再补发）；
    - Runtime 没有正在运行或待回写的轮次；
    - 会话游标与上下文版本均为 0；
    - 所属项目由「一句话创建」建出（``project.initial_prompt`` 非空）；
    - 尚无任何 ``ConversationUserMessage`` 记录。

    :param conversation: 要判断的会话。
    :param state: 由 :func:`~app_spark_api.agent.conversations.services.get_state` 读出的当前状态。
    :return: 待补发的首句原文；无需补发时返回 ``None``。
    """
    # 只给最初承接首句且仍活跃的 1 号会话补发；归档或新开的会话不再重发。
    if conversation.number != 1 or not conversation.is_live:
        return None
    # Runtime 已经在跑或还有事件待回写，说明首轮已经开始。
    if state.running or state.replication_pending:
        return None
    # 已有上下文或回写过的日志/事件，说明会话已经推进过。
    if state.context_version > 0 or state.log_seq > 0 or state.ui_event_seq > 0:
        return None

    # 手动创建的项目没有首句；项目已被并发软删除时同样返回 None。
    project = await Project.objects.filter(pk=conversation.project_id).afirst()
    if project is None or not project.initial_prompt.strip():
        return None

    # 首轮一旦被提交就会写入用户输入记录，据此排除「已发出但尚未回写事件」的情况。
    if await ConversationUserMessage.objects.filter(conversation=conversation).aexists():
        return None
    return project.initial_prompt
