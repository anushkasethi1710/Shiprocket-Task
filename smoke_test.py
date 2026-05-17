import app


def main() -> None:
    sync = app.sync_all()
    assert sync["facts_upserted"] == 30

    margin = app.answer_question("What is my margin summary?")
    assert "Contribution" in margin["answer"]
    assert "shopify:S1001#gross_revenue" in margin["answer"]

    ops = app.answer_question("How many RTOs and what is average delivery time?")
    assert "RTO count" in ops["answer"]
    assert "shiprocket:SR9002#rto_flag" in ops["answer"]

    note = app.answer_question("save note Check COD address confirmation flow")
    assert note["answer"].startswith("Saved note")

    agent = app.run_margin_agent()
    assert agent["status"] == "proposed"
    assert "Estimated weekly saving" in agent["reasoning"]

    print("Smoke test passed")


if __name__ == "__main__":
    main()
