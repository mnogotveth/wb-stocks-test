---
name: executor-vs-customer-questions
description: Which questions go to the customer in docs/questions.md vs. are decided by us as executor
metadata:
  node_type: memory
  type: feedback
  originSessionId: b216ad78-79ad-4b53-b12f-51c23041860b
  modified: 2026-12-07T14:39:24.703Z
---

Решения о том, как устроен сервис (флаги подтверждения записи, где открыта страница статуса и т.п.), принимаем сами как исполнитель. Это не вопросы заказчику: такие Q закрываются со ссылкой на D-решение. Заказчику остаются вопросы о бизнесе и данных (склад, выгрузка, остаток 1, дубли).

**Why:** пользователь закрыл Q10 и Q12 (07.12.2026): «как подтверждать запись и где открыта страница, мы решаем сами как исполнитель».

**How to apply:** не заводить в docs/questions.md вопрос про собственное техническое устройство; сразу писать D-решение в docs/decisions.md. Связано с [[piece-cycle-scope]].
