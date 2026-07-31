"""The contract loader validates itself and the policy against each other."""

from __future__ import annotations

import pytest
import yaml

from nl2sql_guard.catalog import ContractError, load_catalog


def test_contract_loads_with_expected_shape(catalog):
    assert catalog.name == "retail_analytics"
    assert len(catalog.tables) == 10
    assert len(catalog.metrics) == 7
    assert set(catalog.policy.roles) == {"analyst", "finance", "support", "admin"}


def test_join_cardinality_is_symmetric(catalog):
    forward = catalog.find_join("fct_orders", "order_id", "fct_order_items", "order_id")
    backward = catalog.find_join("fct_order_items", "order_id", "fct_orders", "order_id")
    assert forward.cardinality == "one_to_many"
    assert backward.cardinality == "many_to_one"


def test_unknown_join_returns_none(catalog):
    assert catalog.find_join("fct_orders", "order_id", "dim_product", "product_id") is None


def test_pii_columns_are_flagged(catalog):
    assert catalog.is_pii("dim_customer", "email")
    assert not catalog.is_pii("dim_customer", "region")
    assert "dim_employee.ssn_last4" in catalog.pii_columns()


def test_metric_required_filters_are_parsed(catalog):
    metric = catalog.metric("net_revenue")
    columns = {f.column for f in metric.required_filters}
    assert columns == {"fct_orders.status", "fct_orders.is_test"}
    assert metric.grain == ("order_id",)


def test_metric_synonym_matching_prefers_the_longest_phrase(catalog):
    assert catalog.match_metric("what was net revenue last quarter").name == "net_revenue"
    assert catalog.match_metric("how many orders did we ship").name == "order_count"
    assert catalog.match_metric("what colour is the sky") is None


def test_unknown_role_raises(catalog):
    with pytest.raises(ContractError):
        catalog.policy.role("nobody")


def test_missing_contract_file_raises(tmp_path, config):
    with pytest.raises(ContractError):
        load_catalog(tmp_path / "nope.yml", config.policy_file)


def test_policy_denying_an_unknown_column_is_rejected(tmp_path, config):
    policy = yaml.safe_load(config.policy_file.read_text())
    policy["roles"]["analyst"]["denied_columns"].append("dim_customer.not_a_column")
    broken = tmp_path / "policy.yml"
    broken.write_text(yaml.safe_dump(policy))
    with pytest.raises(ContractError, match="unknown column"):
        load_catalog(config.contract_file, broken)


def test_join_with_unknown_cardinality_is_rejected(tmp_path, config):
    contract = yaml.safe_load(config.contract_file.read_text())
    contract["joins"][0]["cardinality"] = "sometimes"
    broken = tmp_path / "contract.yml"
    broken.write_text(yaml.safe_dump(contract))
    with pytest.raises(ContractError, match="unknown cardinality"):
        load_catalog(broken, config.policy_file)
