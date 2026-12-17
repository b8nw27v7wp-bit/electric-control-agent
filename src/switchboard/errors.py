"""switchboard 异常层级。

约定：**业务失败用返回值表达，不用异常**。
`CommandReceipt.status` 和 `SkillResult.ok` 承载业务结果，让模型能看到并自行纠正。

异常只用于三类情况：
1. 编程错误（调用方违反了契约）
2. 配置文件错误（装载期就该炸）
3. 无法恢复的硬件/传输故障（上层无法凭空修复）
"""

from __future__ import annotations


class SwitchboardError(Exception):
    """所有 switchboard 异常的基类。"""


# --------------------------------------------------------------------------- #
# 配置期
# --------------------------------------------------------------------------- #


class ProfileError(SwitchboardError):
    """设备档案非法：点不存在、类型不匹配、地址重叠、值越界等。"""


class SettingsError(SwitchboardError):
    """`llm.yaml` / `runtime.yaml` 等运行时配置非法。装载期就该失败。"""


class SecretStoreError(SwitchboardError):
    """系统凭据库操作失败（写入/删除）。

    不做静默降级：用户要求存进凭据库时，偷偷改成明文写盘是最坏的结果。
    读失败不走这个异常——读不到按「未设置」处理并记 warning。
    """


class LLMError(SwitchboardError):
    """模型调用失败：缺 key、HTTP 错误、响应形状不符。

    模型不可用是**基础设施故障**，不是业务拒绝，所以走异常而不是回执。
    `status_code` / `provider_code` 携带上游的机器可读错误信息，供上层映射成
    可操作的提示；它们不用于向用户回显上游原文（原文可能含敏感信息）。
    """

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        provider_code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.provider_code = provider_code


class PolicyConfigError(SwitchboardError):
    """策略配置非法：规则 id 重复、引用了不存在的设备/点。"""


class WeatherError(SwitchboardError):
    """天气配置非法、取数失败或数据过期。

    天气是不可信外部输入：业务 Skill 捕获后返回失败，绝不拿过期/异常值写设备。
    """


class ScheduleError(SwitchboardError):
    """定时任务参数、调度表达式或存储操作非法。"""


# --------------------------------------------------------------------------- #
# 传输期
# --------------------------------------------------------------------------- #


class TransportError(SwitchboardError):
    """传输层故障的基类。上层可据此把设备标记为离线。"""


class TransportUnavailable(TransportError):
    """无法连接，或连接已断开。"""


class TransportTimeout(TransportError):
    """总线超时。从站无响应或线路故障。"""


class ProtocolError(TransportError):
    """从站返回了异常码，或响应长度/内容不符合预期。

    `retryable` 区分两类失败：
    - 从站异常码是**确定性**失败，重试只会得到同一个答案；
    - 空响应/截断帧更像总线干扰，读路径可以按配置重试。
    写路径永远不重试（重放可能让物理动作执行两次）。
    """

    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


# --------------------------------------------------------------------------- #
# 执行期
# --------------------------------------------------------------------------- #


class CommandRejected(SwitchboardError):
    """写命令被拒绝。

    注意：正常的策略拒绝**不走异常**，而是 `CommandReceipt(status=REJECTED)`。
    这个异常只用于调用方在明确要求"拒绝即失败"的场景（如 CLI 直接操作）。
    """


class VerificationFailed(SwitchboardError):
    """写入后回读值与期望不符。

    调用方通常不捕获它——gateway 会把这种情况转成
    `CommandReceipt(status=VERIFY_MISMATCH)`，并触发告警。
    """


class SkillError(SwitchboardError):
    """Skill 参数或内部不变量错误。业务性失败请用 `SkillResult(ok=False)`。"""


class SignalError(SwitchboardError):
    """信号别名未定义，或指向了不存在的设备/点。

    这是「模型说的是人话、系统说的是地址」这条边界上的错误：
    模型报了一个不存在的名字，应该被告知有哪些可用名字，而不是让它猜。
    """
