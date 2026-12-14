"""Offline tests for response size limits: validation, pushdown into queries, and the allowlist."""

import pytest
from astropy.table import Table

import ads_tools
import executor
import server
from limits import Limits, add_top, find_row_limit, row_limit_pushdown, scoped_attributes
from models.errors import ErrorCode, MCPError
from utils.table_utils import table_to_dict


class TestLimits:
    def test_defaults_come_from_config(self):
        assert Limits.resolve() == Limits(max_rows=20, max_items=50, max_chars=None)

    def test_given_values_win_over_defaults(self):
        limits = Limits.resolve(max_rows=5, defaults=Limits(max_rows=10, max_items=10, max_chars=200))
        assert limits == Limits(max_rows=5, max_items=10, max_chars=200)

    @pytest.mark.parametrize("bad", [{"max_rows": 0}, {"max_items": -1}, {"max_rows": True}])
    def test_values_below_one_are_validation_errors(self, bad):
        with pytest.raises(MCPError) as exc:
            Limits.resolve(**bad)
        assert exc.value.code == ErrorCode.VALIDATION_ERROR


class TestCellLimits:
    def test_list_cells_are_cut_and_reported(self):
        table = Table({"bibcode": ["a", "b"], "citation": [list(range(4000)), list(range(3))]})
        result = table_to_dict(table, Limits(max_items=5))
        assert result["data"][0]["citation"] == [0, 1, 2, 3, 4]
        assert result["data"][1]["citation"] == [0, 1, 2]
        assert result["truncated_columns"] == {"citation": {"max_items": 5, "longest": 4000}}

    def test_nothing_reported_when_nothing_is_cut(self):
        result = table_to_dict(Table({"a": [[1, 2]]}), Limits(max_items=5, max_chars=5))
        assert "truncated_columns" not in result

    def test_full_page_means_total_is_unknown(self):
        # 21 rows were asked for and 21 came back: the archive has at least that many
        result = table_to_dict(Table({"a": list(range(21))}), Limits(max_rows=20), fetch_rows=21)
        assert (result["row_count"], result["total_rows"], result["truncated"]) == (20, None, True)

    def test_short_page_means_total_is_known(self):
        result = table_to_dict(Table({"a": list(range(7))}), Limits(max_rows=20), fetch_rows=21)
        assert (result["row_count"], result["total_rows"], result["truncated"]) == (7, 7, False)


class TestAddTop:
    @pytest.mark.parametrize(
        "query, expected",
        [
            ("SELECT ra, dec FROM basic", "SELECT TOP 21 ra, dec FROM basic"),
            ("  select distinct otype FROM basic", "  select distinct TOP 21 otype FROM basic"),
            ("SELECT TOP 5 ra FROM basic", "SELECT TOP 5 ra FROM basic"),
            ("SELECT DISTINCT top 5 ra FROM basic", "SELECT DISTINCT top 5 ra FROM basic"),
            ("SELECT allwise_id FROM t", "SELECT TOP 21 allwise_id FROM t"),
            ("WITH x AS (SELECT 1) SELECT * FROM x", "WITH x AS (SELECT 1) SELECT * FROM x"),
        ],
    )
    def test_adds_top_only_when_missing(self, query, expected):
        assert add_top(query, 21) == expected


class PagedArchive:
    """Like MAST: the sync wrapper hides `pagesize` behind **kwargs; the async twin names it."""

    def __init__(self):
        self.seen = {}

    def query_region(self, coordinates, **kwargs):
        self.seen = kwargs
        return Table({"obsid": list(range(kwargs.get("pagesize") or 5000))})

    def query_region_async(self, coordinates, *, pagesize=None, page=None):
        """Twin whose signature shows the paging keywords."""

    def query_tap(self, query, *, maxrec=None):
        self.seen = {"maxrec": maxrec}
        return Table({"obsid": list(range(maxrec or 5000))})

    def secret_admin_call(self):
        return "should never run"


class AttributeArchive:
    """Like SIMBAD, VizieR and Gaia: the limit is an attribute of the shared object."""

    ROW_LIMIT = 50

    def query_object(self, object_name):
        return Table({"main_id": list(range(self.ROW_LIMIT))})

    def launch_job(self, query):
        return query


class PropertyArchive:
    def __init__(self):
        self._limit = -1

    @property
    def ROW_LIMIT(self):
        return self._limit

    @ROW_LIMIT.setter
    def ROW_LIMIT(self, value):
        self._limit = value


class SqlArchive:
    def query_sql(self, sql_query):
        self.seen = sql_query
        return Table({"objid": list(range(21 if "TOP 21" in sql_query else 5000))})


class TestFindRowLimit:
    def test_keyword_on_the_method(self):
        archive = PagedArchive()
        assert find_row_limit(archive, "x", "query_tap", archive.query_tap) == ("kwarg", "maxrec")

    def test_keyword_on_the_async_twin(self):
        archive = PagedArchive()
        assert find_row_limit(archive, "x", "query_region", archive.query_region) == ("kwarg", "pagesize")

    def test_attribute(self):
        archive = AttributeArchive()
        assert find_row_limit(archive, "x", "query_object", archive.query_object) == ("attribute", "ROW_LIMIT")

    def test_query_text_wins_over_attribute(self):
        # Gaia has ROW_LIMIT, but launch_job runs the caller's ADQL and ignores it
        archive = AttributeArchive()
        assert find_row_limit(archive, "x", "launch_job", archive.launch_job) == ("query_text", "query")

    def test_attribute_only_for_methods_that_read_it(self):
        archive = AttributeArchive()
        assert find_row_limit(archive, "x", "list_tables", lambda: None) is None

    def test_query_text(self):
        archive = SqlArchive()
        assert find_row_limit(archive, "x", "query_sql", archive.query_sql) == ("query_text", "sql_query")

    def test_none_when_the_archive_has_no_limit(self):
        assert find_row_limit(SqlArchive, "x", "query_object", lambda object_name: None) is None


class TestPushdown:
    def test_page_size_and_first_page_are_added(self):
        archive, params = PagedArchive(), {"coordinates": "M31"}
        with row_limit_pushdown(archive, "mast", "query_region", archive.query_region, params, 20) as pushdown:
            pass
        assert params == {"coordinates": "M31", "pagesize": 21, "page": 1}
        assert (pushdown.via, pushdown.fetch_rows) == ("pagesize", 21)

    def test_callers_own_limit_is_kept(self):
        archive, params = PagedArchive(), {"coordinates": "M31", "pagesize": 500}
        with row_limit_pushdown(archive, "mast", "query_region", archive.query_region, params, 20) as pushdown:
            pass
        assert params["pagesize"] == 500
        assert pushdown.via is None

    def test_attribute_is_set_for_the_call_and_restored(self):
        archive = AttributeArchive()
        with row_limit_pushdown(archive, "simbad", "query_object", archive.query_object, {}, 20) as pushdown:
            assert archive.ROW_LIMIT == 21
        assert archive.ROW_LIMIT == 50
        assert "ROW_LIMIT" not in vars(archive)  # still follows the class default
        assert pushdown.via == "ROW_LIMIT"

    def test_attribute_is_restored_after_an_error(self):
        archive = AttributeArchive()
        archive.ROW_LIMIT = 7
        with pytest.raises(RuntimeError):
            with scoped_attributes(archive, ROW_LIMIT=21):
                raise RuntimeError("archive is down")
        assert archive.ROW_LIMIT == 7

    def test_property_attribute_is_restored(self):
        archive = PropertyArchive()
        with scoped_attributes(archive, ROW_LIMIT=21):
            assert archive.ROW_LIMIT == 21
        assert archive.ROW_LIMIT == -1

    def test_no_row_limit_means_no_change(self):
        archive, params = PagedArchive(), {"coordinates": "M31"}
        with row_limit_pushdown(archive, "mast", "query_region", archive.query_region, params, None) as pushdown:
            pass
        assert params == {"coordinates": "M31"}
        assert pushdown.via is None


class TestExecuteUsesPushdown:
    def run(self, monkeypatch, archive, function_name, params, **limits):
        monkeypatch.setattr(executor, "get_class_instance", lambda name: archive)
        return server.astroquery_execute.fn("mast", function_name, params, **limits)

    def test_wide_search_fetches_one_small_page(self, monkeypatch):
        archive = PagedArchive()
        response = self.run(monkeypatch, archive, "query_region", {"coordinates": "M31"})
        assert archive.seen == {"pagesize": 21, "page": 1}
        assert response["limits"] == {
            "max_rows": 20, "max_items": 50, "max_chars": None, "row_limit_in_query": "pagesize",
        }
        result = response["result"]
        assert (result["row_count"], result["total_rows"], result["truncated"]) == (20, None, True)

    def test_maxrec_keyword(self, monkeypatch):
        archive = PagedArchive()
        response = self.run(monkeypatch, archive, "query_tap", {"query": "SELECT * FROM t"}, max_rows=5)
        assert archive.seen == {"maxrec": 6}
        assert response["result"]["row_count"] == 5

    def test_row_limit_attribute(self, monkeypatch):
        archive = AttributeArchive()
        response = self.run(monkeypatch, archive, "query_object", {"object_name": "M31"}, max_rows=200)
        # The archive's own default of 50 no longer hides rows the caller asked for
        assert response["result"]["row_count"] == 200
        assert response["limits"]["row_limit_in_query"] == "ROW_LIMIT"
        assert archive.ROW_LIMIT == 50

    def test_top_is_added_to_sql(self, monkeypatch):
        archive = SqlArchive()
        response = self.run(monkeypatch, archive, "query_sql", {"sql_query": "SELECT objid FROM PhotoObj"})
        assert archive.seen == "SELECT TOP 21 objid FROM PhotoObj"
        assert response["limits"]["row_limit_in_query"] == "TOP"
        assert response["result"]["total_rows"] is None

    def test_list_cells_are_capped(self, monkeypatch):
        class Papers:
            @staticmethod
            def query_simple(query_string):
                return Table({"bibcode": ["2020A"], "citation": [list(range(4000))]})

        response = self.run(monkeypatch, Papers, "query_simple", {"query_string": "q"}, max_items=3)
        assert response["result"]["data"][0]["citation"] == [0, 1, 2]
        assert response["result"]["truncated_columns"]["citation"]["longest"] == 4000


class TestAllowlist:
    @pytest.mark.parametrize("name", ["secret_admin_call", "_request", "__init__", "seen"])
    def test_functions_not_listed_are_refused(self, monkeypatch, name):
        archive = PagedArchive()
        archive._request = lambda: "should never run"
        monkeypatch.setattr(executor, "get_class_instance", lambda module: archive)
        listed = {f["method"] for f in executor.list_functions("mast")["functions"]}
        assert name not in listed
        response = server.astroquery_execute.fn("mast", name, {})
        assert response["code"] == "VALIDATION_ERROR"
        assert "not available" in response["message"]

    def test_listed_functions_run(self, monkeypatch):
        monkeypatch.setattr(executor, "get_class_instance", lambda module: PagedArchive())
        assert "query_region" in {f["method"] for f in executor.list_functions("mast")["functions"]}

    def test_real_module_hidden_method_is_refused(self):
        # SkyCoord.to_string exists but is not a query-like method, so it is not listed
        response = server.astroquery_execute.fn("coordinates", "to_string", {})
        assert response["code"] == "VALIDATION_ERROR"


class FakeADS:
    """Stands in for astroquery's ADS object; records what each query asked for."""

    ADS_FIELDS = ["bibcode", "citation"]
    NROWS = 10
    SORT = "date desc"

    def __init__(self, rows=100, citations=4000, authors=3):
        self.rows, self.citations, self.authors = rows, citations, authors
        self.asked = None

    def query_simple(self, query_string):
        self.asked = {"fields": list(self.ADS_FIELDS), "rows": self.NROWS, "sort": self.SORT}
        if self.rows == 0:
            raise RuntimeError("No results returned!")
        count = min(self.rows, self.NROWS)
        values = {
            "citation": [[f"cite{i}" for i in range(self.citations)]] * count,
            "author": [[f"author{i}" for i in range(self.authors)]] * count,
            "abstract": ["x" * 500] * count,
        }
        table = Table()
        for field in self.ADS_FIELDS:
            table[field] = values.get(field, [f"{field}{i}" for i in range(count)])
        return table


@pytest.fixture
def fake_ads(monkeypatch):
    import astroquery.nasa_ads

    ads = FakeADS()
    monkeypatch.setattr(astroquery.nasa_ads, "ADS", ads)
    return ads


class TestAdsTools:
    def test_get_paper_leaves_citations_out_by_default(self, fake_ads):
        response = ads_tools.get_paper_details("2020A")
        assert "citation" not in fake_ads.asked["fields"]
        assert "citation_count" in fake_ads.asked["fields"]
        assert fake_ads.asked["rows"] == 1
        assert "citation" not in response["results"][0]

    def test_get_paper_citations_are_capped_and_can_be_raised(self, fake_ads):
        response = ads_tools.get_paper_details("2020A", include_citations=True)
        assert len(response["results"][0]["citation"]) == 50
        assert response["truncated_columns"]["citation"] == {"max_items": 50, "longest": 4000}
        more = ads_tools.get_paper_details("2020A", include_citations=True, max_items=300)
        assert len(more["results"][0]["citation"]) == 300

    def test_get_paper_without_abstract(self, fake_ads):
        ads_tools.get_paper_details("2020A", include_abstract=False)
        assert "abstract" not in fake_ads.asked["fields"]

    def test_get_paper_not_found(self, fake_ads):
        fake_ads.rows = 0
        assert ads_tools.get_paper_details("nope")["success"] is False

    def test_compact_sends_fields_rows_and_sort_to_ads(self, fake_ads):
        response = ads_tools.query_ads_compact("black holes", fields="minimal", max_rows=5)
        assert fake_ads.asked == {
            "fields": ads_tools.FIELD_PRESETS["minimal"], "rows": 6, "sort": "citation_count desc",
        }
        assert (response["row_count"], response["total_rows"], response["truncated"]) == (5, None, True)
        assert response["limits"] == {"max_rows": 5, "max_items": 10, "max_chars": 200}

    def test_compact_shortens_authors_and_abstracts(self, fake_ads):
        fake_ads.authors = 40
        response = ads_tools.query_ads_compact("black holes", max_rows=2)
        paper = response["results"][0]
        assert len(paper["author"]) == 10
        assert paper["abstract"] == "x" * 200 + "..."
        assert set(response["truncated_columns"]) == {"author", "abstract"}

    def test_compact_no_results(self, fake_ads):
        fake_ads.rows = 0
        response = ads_tools.query_ads_compact("nothing matches")
        assert (response["success"], response["row_count"], response["results"]) == (True, 0, [])

    def test_ads_settings_are_restored(self, fake_ads):
        ads_tools.query_ads_compact("black holes", fields="minimal", max_rows=5)
        assert (fake_ads.ADS_FIELDS, fake_ads.NROWS, fake_ads.SORT) == (["bibcode", "citation"], 10, "date desc")
        assert not {"ADS_FIELDS", "NROWS", "SORT"} & set(vars(fake_ads))
