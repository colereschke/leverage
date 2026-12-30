"""The rule document schema and its compiler into solver constraints, one module per rule type."""

from leverage.rules.schema import RuleDocument, load_rule_document

# Default rule documents for the FEAT-008 config presets. Small- and large-field GPP share one;
# they differ only in ownership column, which belongs to the config.
CASH_RULES = RuleDocument(version=1)
GPP_RULES = RuleDocument.model_validate(
    {
        "version": 1,
        "stackDefault": {"minPass": 1},
        "maxExposure": 50,
        "rules": [{"type": "uniqueness", "minUnique": 3}],
    }
)

__all__ = ["CASH_RULES", "GPP_RULES", "RuleDocument", "load_rule_document"]
