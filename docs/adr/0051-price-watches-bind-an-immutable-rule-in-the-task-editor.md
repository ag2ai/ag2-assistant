# Price Watches bind an immutable rule in the Task editor

[ADR 0014](0014-task-page-inline-edit-mode.md) keeps creation and editing on one
inline page, but its prompt requirement applies only to prompt Tasks. A Price
Watch instead requires a quote, a threshold rule and a saved Card instance
revision, all committed together on Save. The name, description and schedule
remain editable. Changing the rule or bound revision requires a new Task so its
baseline and Run history always describe the same comparison.
