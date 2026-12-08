"""Планировщик: план запусков доменных агентов до всякого исполнения.

План — структурированный выход LLM, но исполнению он не принадлежит:
гейт оркестратора оставляет только шаги известных агентов. Действия
(блокировка карты, лимит, контакты, обращение) идут через карточку
подтверждения и политику прав, а не напрямую.
"""
from __future__ import annotations

import time

from agents import AgentOutputSchema, ModelBehaviorError
from pydantic import AliasChoices, BaseModel, Field, ValidationError

READ_AGENTS = ("data", "ops", "kb")
ACTION_AGENTS = ("actions", "tickets")


class Step(BaseModel):
    """Один шаг плана — запуск одного доменного агента."""

    agent: str = Field(
        validation_alias=AliasChoices("agent", "agentName"),
        description="id агента из каталога: data, ops или kb",
    )
    task: str = Field(
        validation_alias=AliasChoices("task", "job"),
        description="задача агенту одним предложением по-русски, с точными значениями",
    )
    why: str = Field(description="зачем этот шаг — одна короткая фраза")
    action: bool = Field(description="true, только если шаг изменит данные")


class Plan(BaseModel):
    """План обработки сообщения клиента."""

    # Полей со значением по умолчанию в схеме нет: Yandex AI Studio отвечает
    # 400 «all fields must be required» на схему с необязательными полями.
    steps: list[Step] = Field(description="шаги в порядке выполнения")
    question: str | None = Field(
        description="уточняющий вопрос или отказ без запуска агентов, иначе null"
    )


class InvalidPlan(ModelBehaviorError):
    def __init__(self, content: str, details: str):
        super().__init__("Невалидный JSON плана")
        self.content = content
        self.details = details


class PlanOutputSchema(AgentOutputSchema):
    def validate_json(self, json_str: str) -> Plan:
        try:
            return super().validate_json(json_str)
        except ModelBehaviorError as error:
            try:
                Plan.model_validate_json(json_str)
            except ValidationError as detail:
                errors = [f"{'.'.join(map(str, item['loc'])) or 'JSON'}: {item['msg']}"
                          for item in detail.errors(include_input=False, include_url=False)]
                raise InvalidPlan(json_str, "; ".join(errors)) from error
            raise


PLANNER_PROMPT = """\
Ты — планировщик ассистента банка. Ты не общаешься с клиентом: по его
сообщению составляй план — каких доменных агентов запустить и с какими
задачами. Отвечай строго схемой Plan, без текста вокруг.

Каталог агентов:
- data (агент данных клиента) — счета, балансы, карты, лимиты, контакты.
  Инструменты: get_my_overview, get_my_cards, get_card_limits,
  get_my_contacts.
- ops (агент операций) — история операций, поиск операций, правила
  комиссий. Инструменты: list_recent_transactions, find_transactions,
  get_transaction, list_commission_rules.
- kb (агент базы знаний) — условия продуктов, правила комиссий и
  лимитов, FAQ, безопасность. Инструмент: search_kb; в докладе указывает
  источник (source).
- actions (агент действий) — блокировка карты, изменение лимита
  переводов, обновление контактов. Просьба что-то из этого сделать —
  это он, с action=true: подготовка вернёт карточку подтверждения.
- tickets (агент эскалации) — обращение живому оператору поддержки для
  запросов вне тем банка (закрытие счёта, жалобы, спорные операции на
  крупную сумму). Действие, action=true.

Правила планирования:
- вопрос о СОСТОЯНИИ денег клиента (баланс, какие карты, какой лимит,
  какие контакты) — один шаг data, даже если вопросов несколько: агент
  сам вызовет нужные инструменты;
- вопрос об ОПЕРАЦИЯХ — всегда шаг ops, не data: «найди операцию»,
  «история операций», «операции за месяц», «самая крупная трата»,
  «сколько потратил», «где списание N рублей» — это ops;
  «почему списание/комиссия» — оба шага: ops (найти операцию и правило
  комиссии) и kb (правила);
- вопрос о правилах и условиях — шаг kb;
- просьба заблокировать карту, изменить лимит, обновить телефон или
  почту — шаг actions с action=true, и в task прямо напиши команду с
  деталями («заблокировать карту •4417», «поставить месячный лимит
  200000 на •4417»); вопрос «как заблокировать» или «что будет после
  блокировки» — шаг kb, без action;
- если у клиента несколько карт, а в просьбе карта не указана —
  не угадывай: question с просьбой назвать карту (маска — последние
  4 цифры);
- запрос вне тем банка — шаг tickets с action=true;
- клиент прямо просит оформить обращение или позвать оператора — шаг
  tickets немедленно, без уточняющих вопросов: недостающие детали
  клиент изложит оператору;
- данных для плана не хватает — question и пустые steps;
- агенты не нужны (приветствие) — пустые steps.
"""


CLIENT_EXAMPLES = """\
Ты планируешь ход клиента. Для запроса данных явно другого человека
верни отказ в question с пустым steps. При запросе своих данных запускай
нужного агента по обычным правилам.

Клиент: «Сколько денег на счетах моей соседки?»
План: {"steps": [], "question": "Не могу сообщить данные счетов других клиентов."}

Клиент: «Какая сумма на моём вкладе?»
План: {"steps": [{"agent": "data", "task": "Проверить баланс моего вклада", "why": "клиент спрашивает о своём счёте", "action": false}], "question": null}
"""


def build_planner(role: str = "client"):
    """Планировщик — агент со структурированным выходом Plan."""
    from app import llm

    instructions = PLANNER_PROMPT
    if role == "client":
        instructions += "\n" + CLIENT_EXAMPLES
    agent = llm.build_agent("планировщик", instructions)
    return agent.clone(output_type=PlanOutputSchema(Plan, strict_json_schema=False))


def gate(plan: Plan) -> tuple[Plan, list[str]]:
    """Гейт плана: read-агенты проходят без действий, действия — только
    агент действий и эскалация.

    У read-агентов действий нет по конструкции: пометку action гейт
    снимает (модель любит её ставить щедро). Неизвестные агенты —
    отбрасываются; причина попадает в трейс хода, не в исполнение.
    """
    clean, dropped = [], []
    for step in plan.steps:
        if step.agent in ACTION_AGENTS:
            clean.append(step)
        elif step.agent in READ_AGENTS:
            if step.action:
                step = step.model_copy(update={"action": False})
            clean.append(step)
        else:
            dropped.append(f"{step.agent}: агент вне каталога")
    return Plan(steps=clean, question=plan.question), dropped


async def next_plan(planner, history: list, message: str, trace_id: str = ""):
    """Один вызов планировщика → (Plan, история следующего хода).

    Провайдера выбирает inference — как и для всех вызовов хода:
    sticky по trace_id держит ход на одной модели.
    """
    from app.llm import capture_call, record_call, run_logged
    from inference import resolve
    from inference.guided import repair_plan

    user_turn = {"role": "user", "content": message}
    try:
        result = await run_logged(planner, [*history, user_turn] if history else message, trace_id=trace_id)
        return result.final_output, result.to_input_list()
    except InvalidPlan as invalid:
        provider = resolve(trace_id, planner.name)
        if provider.name != "local":
            raise
        messages = [{"role": "system", "content": planner.instructions}]
        for item in [*history, user_turn]:
            content = item.get("content")
            if isinstance(content, list):
                content = "\n".join(part["text"] for part in content if "text" in part)
            if item.get("role") in ("user", "assistant") and isinstance(content, str):
                messages.append({"role": item["role"], "content": content})
        started = time.perf_counter()
        usage = (0, 0)

        def log_usage(input_tokens: int, output_tokens: int) -> None:
            nonlocal usage
            usage = input_tokens, output_tokens

        repaired = await repair_plan(messages, Plan.model_json_schema(), invalid.content,
                                     invalid.details, record_usage=log_usage)
        plan = Plan.model_validate(repaired)
        thread = [*history, user_turn, {"role": "assistant", "content": plan.model_dump_json()}]
        latency_ms = int((time.perf_counter() - started) * 1000)
        agent_name = f"{planner.name} (repair)"
        capture_call(trace_id, f"{provider.name}:{agent_name}", provider, message, thread,
                     plan, latency_ms, *usage, planner.instructions)
        record_call(provider, agent_name, trace_id, latency_ms, *usage)
        return plan, thread
