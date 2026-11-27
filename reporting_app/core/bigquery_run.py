"""BigQuery query execution module.

Features:
- Parameter substitution for {param_name} placeholders
- Automatic query classification:
    - CREATE TABLE / INSERT INTO -> executes on BigQuery, no CSV export
    - Pure SELECT -> executes on BigQuery and exports results to ./reports/<report-name>/outputs/<query_name>.csv
- Uses Application Default Credentials (ADC) configured via 'gcloud auth application-default login'
"""

import csv
from datetime import datetime, timezone
import logging
import os
from pathlib import Path
import re
from typing import Any, Dict, List, Optional, Tuple
import warnings

from reporting_app.core.bigquery_client_manager import (
    LazyBigQueryModule,
    configure_bigquery_env,
    invalidate_on_auth_error,
    is_forbidden_error,
    is_unauthorized_error,
    run_with_bigquery_auth_retry,
)

configure_bigquery_env()

bigquery = LazyBigQueryModule()

logger = logging.getLogger(__name__)

# Default timeouts (in seconds) for BigQuery operations to fail fast instead of hanging indefinitely
DEFAULT_BQ_QUERY_TIMEOUT = 60.0
DEFAULT_BQ_JOB_RESULT_TIMEOUT = 300.0


def format_bigquery_error(exc: Exception, project_id: Optional[str] = None) -> str:
    """Format BigQuery, IAM permission, and authentication exceptions into clear, actionable messages."""
    invalidate_on_auth_error(exc)
    msg = str(exc)
    err_lower = msg.lower()

    if is_forbidden_error(exc) or "403" in msg or "access denied" in err_lower or "permission" in err_lower:
        proj_str = f" in project '{project_id}'" if project_id else ""
        guidance = (
            f"BigQuery IAM Permission Denied (403){proj_str}.\n"
            f"Details: {msg}\n\n"
            f"Action Required:\n"
            f"• To run queries and create jobs, grant role: 'roles/bigquery.jobUser' (or permission 'bigquery.jobs.create'){proj_str}.\n"
            f"• To read datasets and tables, grant role: 'roles/bigquery.dataViewer'.\n"
            f"• To write/create workbench tables, grant role: 'roles/bigquery.dataEditor'."
        )
        return guidance

    if is_unauthorized_error(exc) or "401" in msg or "credentials" in err_lower:
        return (
            f"BigQuery Authentication Error:\n"
            f"Details: {msg}\n\n"
            f"Action Required:\n"
            f"Run 'gcloud auth application-default login' in your terminal to re-authenticate."
        )

    return f"BigQuery Error: {msg}"

# Regex to detect statements that modify/create tables instead of returning rows
_MODIFY_TABLE_RE = re.compile(
    r"\b(?:CREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMP\s+|TEMPORARY\s+)?TABLE|INSERT\s+INTO|MERGE\s+INTO)\b",
    re.IGNORECASE,
)


def substitute_parameters(sql: str, parameters: Dict[str, str]) -> str:
    """Replace all {param_name} placeholders with their supplied values using string.format()."""
    if not parameters:
        return sql
    # string.format requires all keys present or defaultdict-like behavior
    # Use format_map with a fallback mapping so any non-matching bracket syntax is preserved safely
    class SafeFormatDict(dict):
        def __missing__(self, key):
            return "{" + key + "}"

    return sql.format_map(SafeFormatDict(parameters))


def is_csv_export_query(sql: str) -> bool:
    """Determine whether the query should export results to a CSV file.

    Returns:
        True if the query has at least one standalone SELECT statement (not saving into a table).
        False otherwise.
    """
    from reporting_app.core.sql_parser import scan_select_output_tables

    csv_tables = scan_select_output_tables(sql)
    return len(csv_tables) > 0


def _format_bytes(num_bytes: int) -> str:
    """Format byte counts into a compact human-readable string."""
    val = max(0, int(num_bytes or 0))
    if val < 1024:
        return f"{val} B"
    for unit in ("KB", "MB", "GB", "TB", "PB"):
        val /= 1024.0
        if val < 1024.0 or unit == "PB":
            return f"{val:.2f} {unit}" if unit != "KB" else f"{val:.1f} {unit}"
    return f"{val:.2f} PB"


def dry_run_bigquery_sql(
    sql_text: str,
    parameters: Optional[Dict[str, str]] = None,
    project_id: Optional[str] = None,
    client: Optional[Any] = None,
) -> Dict[str, Any]:
    """Validate SQL text natively using BigQuery's dry_run mode without executing or billing."""
    from reporting_app.core.sql_parser import extract_project_id_from_sql

    substituted_sql = substitute_parameters(sql_text or "", parameters or {})
    if not substituted_sql.strip():
        return {
            "valid": False,
            "error_message": "SQL query is empty.",
            "full_error": "Cannot run BigQuery dry-run on an empty SQL query.",
            "line": None,
            "col": None,
            "project_id": project_id,
        }

    resolved_project = project_id
    if not resolved_project:
        try:
            from reporting_app.persistence.database import DatabaseManager
            from reporting_app.persistence.repository import Repository
            repo = Repository(DatabaseManager())
            wb = repo.get_workbench_dataset().strip()
            if wb and "." in wb:
                resolved_project = wb.split(".")[0].strip()
        except Exception:
            pass

    if not resolved_project:
        resolved_project = extract_project_id_from_sql(substituted_sql)

    if resolved_project and not os.environ.get("GOOGLE_CLOUD_PROJECT"):
        os.environ["GOOGLE_CLOUD_PROJECT"] = resolved_project

    class _NoProjectError(Exception):
        pass

    active_project = resolved_project

    def _do_dry_run(cli: Any) -> Tuple[str, Any]:
        nonlocal active_project
        proj = resolved_project or getattr(cli, "project", None)
        if not proj:
            raise _NoProjectError()
        active_project = proj
        job_config = bigquery.QueryJobConfig(dry_run=True, use_query_cache=False)
        qjob = cli.query(
            substituted_sql,
            job_config=job_config,
            project=proj,
            job_retry=None,
            timeout=30.0,
        )
        return proj, qjob

    try:
        active_project, query_job = run_with_bigquery_auth_retry(
            resolved_project,
            _do_dry_run,
            explicit_client=client,
            client_factory=bigquery.Client,
        )
        total_bytes = int(getattr(query_job, "total_bytes_processed", 0) or 0)
        human_bytes = _format_bytes(total_bytes)
        return {
            "valid": True,
            "total_bytes_processed": total_bytes,
            "formatted_bytes": human_bytes,
            "project_id": active_project,
            "message": f"✓ Valid ({human_bytes} est.)",
        }
    except _NoProjectError:
        msg = (
            "No Google Cloud project resolved. Configure Workbench Dataset in Settings "
            "or reference a project in the SQL query."
        )
        return {
            "valid": False,
            "error_message": msg,
            "full_error": msg,
            "line": None,
            "col": None,
            "project_id": None,
        }
    except Exception as exc:
        raw_msg = str(exc)
        loc_match = re.search(r"at\s+\[(\d+):(\d+)\]", raw_msg)
        err_line = int(loc_match.group(1)) if loc_match else None
        err_col = int(loc_match.group(2)) if loc_match else None
        full_err = format_bigquery_error(exc, active_project)
        clean_summary = raw_msg.splitlines()[0].strip() if raw_msg else str(exc)
        if clean_summary.startswith("400 "):
            clean_summary = clean_summary[4:].strip()
        if "POST https://" in clean_summary:
            # Strip long API endpoint URL prefix from google.api_core BadRequest strings
            parts = clean_summary.split(": ", 1)
            if len(parts) == 2 and parts[1].strip():
                clean_summary = parts[1].strip()
        return {
            "valid": False,
            "error_message": clean_summary,
            "full_error": full_err,
            "line": err_line,
            "col": err_col,
            "project_id": active_project,
        }


def run_bigquery_script(
    sql_script_path: str | Path,
    report_name: str,
    outputs_dir: str | Path,
    parameters: Optional[Dict[str, str]] = None,
    project_id: Optional[str] = None,
    stream_to_csv: bool = False,
    client: Optional[Any] = None,
    output_filename: Optional[str] = None,
    on_job_created: Optional[Any] = None,
    preview_row_limit: int = 0,
) -> Dict[str, Any]:
    """Execute a single query script and conditionally export results to CSV.

    Parameters:
        sql_script_path: Path to the .sql file.
        report_name: Name of the report.
        outputs_dir: Path to ./reports/<report-name>/outputs/.
        parameters: Key-value parameter dictionary.
        project_id: Optional GCP project ID override (defaults to first FROM statement table address or ADC).
        stream_to_csv: Stream large result sets directly to CSV.
        client: Optional pre-configured bigquery.Client.
        output_filename: Optional custom CSV filename (e.g. 'custom_name.csv').
        on_job_created: Optional callback invoked with the created BigQuery QueryJob.

    Returns:
        Dictionary with execution details: query_name, is_export, output_file, row_count, status.
    """
    from reporting_app.core.sql_parser import extract_project_id_from_sql, scan_query_tables

    t_start = datetime.now(timezone.utc)

    sql_path = Path(sql_script_path)
    if not sql_path.exists():
        raise FileNotFoundError(f"SQL file not found: {sql_path}")

    raw_sql = sql_path.read_text(encoding="utf-8", errors="replace")
    substituted_sql = substitute_parameters(raw_sql, parameters or {})

    query_name = sql_path.stem
    input_tables, output_tables, output_csv_tables = scan_query_tables(substituted_sql)
    should_export = len(output_csv_tables) > 0 or is_csv_export_query(substituted_sql)
    has_output_tables = len(output_tables) > 0

    # Requirement 5: automatically pass and use the bigquery projectid based off
    # the first 'from' statement table address of the query being run
    # Removed due to unwanted project ids used. Take project id from workbench dataset.
    # if not project_id:
    #     project_id = extract_project_id_from_sql(substituted_sql)

    # Fallback to workbench dataset project if configured
    if not project_id:
        try:
            from reporting_app.persistence.database import DatabaseManager
            from reporting_app.persistence.repository import Repository
            repo = Repository(DatabaseManager())
            wb = repo.get_workbench_dataset().strip()
            if wb and "." in wb:
                project_id = wb.split(".")[0].strip()
        except Exception:
            pass

    # Secondary fallback: extract project from the first table referenced in the SQL script
    if not project_id:
        project_id = extract_project_id_from_sql(substituted_sql)

    out_dir = Path(outputs_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    # Determine target output CSV filenames
    target_csv_filenames: List[str] = []
    if output_filename:
        if isinstance(output_filename, (list, tuple)):
            target_csv_filenames = [str(f).strip() for f in output_filename if str(f).strip()]
        elif "," in str(output_filename):
            target_csv_filenames = [s.strip() for s in str(output_filename).split(",") if s.strip()]
        else:
            target_csv_filenames = [str(output_filename).strip()]
    elif output_csv_tables:
        target_csv_filenames = list(output_csv_tables)
    else:
        target_csv_filenames = [f"{query_name}.csv"]

    # Ensure all filenames have .csv extension
    target_csv_filenames = [
        f if f.lower().endswith(".csv") else f"{f}.csv"
        for f in target_csv_filenames
    ]

    if project_id and not os.environ.get("GOOGLE_CLOUD_PROJECT"):
        os.environ["GOOGLE_CLOUD_PROJECT"] = project_id

    class _NoProjectError(Exception):
        pass

    logger.info(
        f"Submitting BigQuery job for {query_name} (Project: {project_id or 'auto'}, "
        f"Export to CSV: {should_export}, Create Tables: {has_output_tables})"
    )
    t_submit_start = datetime.now(timezone.utc)
    active_project = project_id

    def _submit_query(cli: Any) -> Tuple[Any, str, Any]:
        nonlocal active_project
        resolved = project_id or getattr(cli, "project", None)
        if not resolved:
            raise _NoProjectError()
        active_project = resolved
        # Pass job_retry=None and explicit timeout so permission errors fail fast instead of retrying for 10-40 mins
        qjob = cli.query(
            substituted_sql,
            project=resolved,
            job_retry=None,
            timeout=DEFAULT_BQ_QUERY_TIMEOUT,
        )
        return cli, resolved, qjob

    try:
        client, active_project, query_job = run_with_bigquery_auth_retry(
            project_id,
            _submit_query,
            explicit_client=client,
            client_factory=bigquery.Client,
        )
    except _NoProjectError as e:
        raise RuntimeError(
            "No Google Cloud project specified or resolved for BigQuery execution. "
            "Please configure the Workbench Dataset (e.g. 'my-project.my_dataset') in Settings, "
            "or specify a project in the SQL query table addresses."
        ) from e
    except Exception as e:
        raise RuntimeError(format_bigquery_error(e, active_project)) from e

    t_submit_end = datetime.now(timezone.utc)
    submit_duration = (t_submit_end - t_submit_start).total_seconds()
    job_id = getattr(query_job, "job_id", "unknown")
    logger.info(f"[{query_name}] BigQuery Job created: {job_id} (API submission took {submit_duration:.2f}s)")

    if callable(on_job_created):
        try:
            on_job_created(query_job)
        except Exception as e:
            logger.debug(f"on_job_created callback error: {e}")

    logger.info(f"[{query_name}] Waiting for BigQuery job {job_id} to complete...")
    t_wait_start = datetime.now(timezone.utc)
    try:
        # Pass job_retry=None and bounded timeout for job completion
        results = query_job.result(
            job_retry=None,
            timeout=DEFAULT_BQ_JOB_RESULT_TIMEOUT,
        )
    except Exception as e:
        invalidate_on_auth_error(e)
        raise RuntimeError(format_bigquery_error(e, active_project)) from e

    t_wait_end = datetime.now(timezone.utc)
    job_wait_duration = (t_wait_end - t_wait_start).total_seconds()
    logger.info(f"[{query_name}] BigQuery server execution finished in {job_wait_duration:.2f}s")

    total_row_count = 0
    exported_paths: List[str] = []
    export_details: List[Dict[str, Any]] = []
    preview_entries: List[Dict[str, Any]] = []
    eff_preview_limit = max(0, int(preview_row_limit or 0))

    def export_row_iterator_to_file(row_iter: Any, out_file: Path) -> int:
        t_export_start = datetime.now(timezone.utc)
        written_count = 0
        total_rows_meta = getattr(row_iter, "total_rows", None)
        auto_stream = (isinstance(total_rows_meta, (int, float)) and total_rows_meta > 500_000)
        use_stream = stream_to_csv or auto_stream
        row_schema = getattr(row_iter, "schema", None) if eff_preview_limit > 0 else None
        stream_preview_rows: List[List[Any]] = []
        stream_preview_cols: List[str] = []
        stream_preview_types: List[str] = []
        stream_preview_modes: List[str] = []

        if eff_preview_limit > 0 and row_schema is not None:
            try:
                from reporting_app.core.result_preview_cache import extract_schema_metadata

                stream_preview_cols, stream_preview_types, stream_preview_modes = extract_schema_metadata(row_schema)
            except Exception:
                pass

        if auto_stream and not stream_to_csv:
            logger.info(
                f"Auto-enabling stream_to_csv for {out_file.name}: "
                f"result set has {int(total_rows_meta):,} rows (> 500,000 threshold)."
            )

        captured_preview: Optional[Dict[str, Any]] = None

        def _record_stream_row(row_obj: Any) -> None:
            if eff_preview_limit <= 0 or len(stream_preview_rows) >= eff_preview_limit:
                return
            try:
                from reporting_app.core.result_preview_cache import serialize_preview_value

                if not stream_preview_cols and hasattr(row_obj, "keys"):
                    stream_preview_cols.extend(str(k) for k in row_obj.keys())
                stream_preview_rows.append([serialize_preview_value(v) for v in row_obj.values()])
            except Exception:
                pass

        if use_stream:
            logger.info(f"[{query_name}] Streaming rows page-by-page to {out_file.name}...")
            with open(out_file, "w", newline="", encoding="utf-8") as csvfile:
                writer = csv.writer(csvfile)
                header_written = False
                for page in row_iter.pages:
                    for row in page:
                        if not header_written:
                            writer.writerow(row.keys())
                            header_written = True
                        writer.writerow(list(row.values()))
                        _record_stream_row(row)
                        written_count += 1
        else:
            logger.info(f"[{query_name}] Downloading result set to DataFrame for {out_file.name}...")
            try:
                df = row_iter.to_dataframe(create_bqstorage_client=False)
                df.to_csv(out_file, index=False)
                written_count = len(df)
                if eff_preview_limit > 0:
                    try:
                        from reporting_app.core.result_preview_cache import (
                            build_preview_from_dataframe,
                            make_csv_cache_key,
                        )

                        captured_preview = build_preview_from_dataframe(
                            df=df,
                            limit=eff_preview_limit,
                            key=make_csv_cache_key(out_file),
                            display_name=out_file.name,
                            schema=row_schema,
                            total_rows=written_count,
                            source="bigquery",
                            source_detail="BigQuery Query",
                        ).to_dict()
                    except Exception as prev_err:
                        logger.debug(f"Preview extraction from DataFrame skipped for {out_file.name}: {prev_err}")
            except Exception as df_err:
                logger.debug(f"Dataframe conversion fallback to manual CSV writing: {df_err}")
                with open(out_file, "w", newline="", encoding="utf-8") as csvfile:
                    writer = csv.writer(csvfile)
                    header_written = False
                    for page in row_iter.pages:
                        for row in page:
                            if not header_written:
                                writer.writerow(row.keys())
                                header_written = True
                            writer.writerow(list(row.values()))
                            _record_stream_row(row)
                            written_count += 1

        if eff_preview_limit > 0 and captured_preview is None and (stream_preview_cols or stream_preview_rows):
            try:
                from reporting_app.core.result_preview_cache import ResultPreviewData, make_csv_cache_key

                captured_preview = ResultPreviewData(
                    key=make_csv_cache_key(out_file),
                    display_name=out_file.name,
                    columns=stream_preview_cols,
                    column_types=stream_preview_types if len(stream_preview_types) == len(stream_preview_cols) else [],
                    column_modes=stream_preview_modes if len(stream_preview_modes) == len(stream_preview_cols) else [],
                    rows=stream_preview_rows,
                    total_rows=written_count,
                    row_limit=eff_preview_limit,
                    truncated=written_count > len(stream_preview_rows),
                    source="bigquery",
                    source_detail="BigQuery Query",
                ).to_dict()
            except Exception as prev_err:
                logger.debug(f"Stream preview assembly skipped for {out_file.name}: {prev_err}")

        if captured_preview is not None:
            preview_entries.append(captured_preview)

        t_export_end = datetime.now(timezone.utc)
        export_dur = (t_export_end - t_export_start).total_seconds()
        logger.info(f"[{query_name}] CSV export completed: {written_count:,} rows written to {out_file.name} in {export_dur:.2f}s")
        return written_count

    # Check child jobs for multi-statement scripts or telemetry
    child_jobs: List[Any] = []
    try:
        if client is not None and hasattr(client, "list_jobs"):
            raw_jobs = client.list_jobs(parent_job=query_job)
            if hasattr(raw_jobs, "__iter__"):
                child_jobs = list(raw_jobs)
    except Exception as e:
        logger.debug(f"Checking multi-query script child jobs: {e}")

    # In case list_jobs returns in reverse chronological order, ensure proper order
    if len(child_jobs) > 1:
        try:
            child_jobs.reverse()
        except Exception:
            pass

    if should_export:
        child_select_results: List[Any] = []
        for child_job in child_jobs:
            if hasattr(child_job, "destination") and child_job.destination:
                try:
                    child_res = child_job.result()
                    if getattr(child_res, "total_rows", 0) is not None and child_res.total_rows > 0:
                        child_select_results.append(child_res)
                except Exception as c_err:
                    logger.debug(f"Error fetching child job result: {c_err}")

        if child_select_results:
            for idx, c_res in enumerate(child_select_results):
                fname = target_csv_filenames[idx] if idx < len(target_csv_filenames) else f"{query_name}_{idx+1}.csv"
                dest_file = out_dir / fname
                cnt = export_row_iterator_to_file(c_res, dest_file)
                total_row_count += cnt
                exported_paths.append(str(dest_file))
                export_details.append({"filename": dest_file.name, "path": str(dest_file), "row_count": cnt})
                logger.info(f"Exported {cnt} rows to {dest_file}")
        else:
            fname = target_csv_filenames[0] if target_csv_filenames else f"{query_name}.csv"
            dest_file = out_dir / fname
            cnt = export_row_iterator_to_file(results, dest_file)
            total_row_count += cnt
            exported_paths.append(str(dest_file))
            export_details.append({"filename": dest_file.name, "path": str(dest_file), "row_count": cnt})
            logger.info(f"Exported {cnt} rows to {dest_file}")
    else:
        # Determine rows created/added to destination or created table(s)
        dml_rows = getattr(query_job, "num_dml_affected_rows", None)
        if isinstance(dml_rows, (int, float)) and dml_rows >= 0:
            total_row_count = int(dml_rows)
        else:
            dest_ref = getattr(query_job, "destination", None)
            if dest_ref:
                try:
                    table_obj = client.get_table(dest_ref)
                    if getattr(table_obj, "num_rows", None) is not None:
                        total_row_count = table_obj.num_rows
                except Exception as e:
                    logger.debug(f"Failed to fetch num_rows from job destination {dest_ref}: {e}")

            if total_row_count == 0 and output_tables:
                for tbl in output_tables:
                    try:
                        table_obj = client.get_table(tbl)
                        if getattr(table_obj, "num_rows", None) is not None:
                            total_row_count += table_obj.num_rows
                    except Exception as e:
                        logger.debug(f"Failed to fetch num_rows from table {tbl}: {e}")

        logger.info(f"Query {query_name} completed table creation/update in BigQuery ({total_row_count} rows).")

    if eff_preview_limit > 0 and has_output_tables:
        try:
            from reporting_app.core.result_preview_cache import fetch_bigquery_table_preview

            for tbl in output_tables:
                try:
                    pdata = fetch_bigquery_table_preview(
                        tbl,
                        limit=eff_preview_limit,
                        project_id=active_project,
                        client=client,
                    )
                    preview_entries.append(pdata.to_dict())
                except Exception as prev_err:
                    logger.debug(f"Preview capture skipped for output table {tbl}: {prev_err}")
        except Exception as prev_imp_err:
            logger.debug(f"Preview capture unavailable for output tables: {prev_imp_err}")

    exported_path_str = ", ".join(exported_paths) if exported_paths else None
    t_end = datetime.now(timezone.utc)
    wall_duration_sec = (t_end - t_start).total_seconds()

    # BigQuery Execution Telemetry
    started_dt = getattr(query_job, "started", None)
    job_started_iso = started_dt.isoformat() if isinstance(started_dt, datetime) else None
    ended_dt = getattr(query_job, "ended", None)
    job_ended_iso = ended_dt.isoformat() if isinstance(ended_dt, datetime) else None
    bq_duration_sec = 0.0
    if isinstance(started_dt, datetime) and isinstance(ended_dt, datetime):
        try:
            diff = (ended_dt - started_dt).total_seconds()
            if isinstance(diff, (int, float)):
                bq_duration_sec = float(diff)
        except Exception:
            pass

    # Use wall-clock duration as primary so it includes queueing and local file export
    duration_sec = max(wall_duration_sec, bq_duration_sec)

    # Telemetry attributes with fallback to child jobs for multi-statement scripts
    cache_hit = getattr(query_job, "cache_hit", None)
    if not isinstance(cache_hit, bool):
        cache_hit = None

    total_bytes_processed = getattr(query_job, "total_bytes_processed", None)
    if not isinstance(total_bytes_processed, (int, float)):
        total_bytes_processed = None

    total_bytes_billed = getattr(query_job, "total_bytes_billed", None)
    if not isinstance(total_bytes_billed, (int, float)):
        total_bytes_billed = None

    slot_millis = getattr(query_job, "slot_millis", None)
    if not isinstance(slot_millis, (int, float)):
        slot_millis = None

    if child_jobs:
        if cache_hit is None:
            child_hits = [
                getattr(cj, "cache_hit", None)
                for cj in child_jobs
                if isinstance(getattr(cj, "cache_hit", None), bool)
            ]
            if child_hits:
                cache_hit = any(child_hits)

        if total_bytes_processed is None:
            tb_proc = sum(
                int(getattr(cj, "total_bytes_processed", 0))
                for cj in child_jobs
                if isinstance(getattr(cj, "total_bytes_processed", None), (int, float))
            )
            if tb_proc > 0:
                total_bytes_processed = tb_proc

        if total_bytes_billed is None:
            tb_bill = sum(
                int(getattr(cj, "total_bytes_billed", 0))
                for cj in child_jobs
                if isinstance(getattr(cj, "total_bytes_billed", None), (int, float))
            )
            if tb_bill > 0:
                total_bytes_billed = tb_bill

        if slot_millis is None:
            sm = sum(
                int(getattr(cj, "slot_millis", 0))
                for cj in child_jobs
                if isinstance(getattr(cj, "slot_millis", None), (int, float))
            )
            if sm > 0:
                slot_millis = sm

    bytes_proc_str = f"{total_bytes_processed / (1024**2):.1f} MB" if total_bytes_processed is not None else "N/A"
    bytes_billed_str = f"{total_bytes_billed / (1024**2):.1f} MB" if total_bytes_billed is not None else "N/A"
    slot_sec_str = f"{slot_millis / 1000.0:.2f}s" if slot_millis is not None else "N/A"
    cache_str = "YES" if cache_hit else "NO"
    logger.info(
        f"[{query_name}] Summary: total_wall={wall_duration_sec:.2f}s | bq_exec={bq_duration_sec:.2f}s | "
        f"cached={cache_str} | processed={bytes_proc_str} | billed={bytes_billed_str} | slot_time={slot_sec_str}"
    )

    return {
        "query_name": query_name,
        "is_export": should_export,
        "has_output_tables": has_output_tables,
        "output_tables": output_tables,
        "output_file": exported_path_str,
        "output_files": exported_paths,
        "export_details": export_details,
        "row_count": total_row_count if (should_export or has_output_tables or total_row_count > 0) else None,
        "status": "SUCCESS",
        "project_id": project_id,
        "submitted_query": substituted_sql,
        "job_started": job_started_iso,
        "job_ended": job_ended_iso,
        "duration_seconds": duration_sec,
        "bq_duration_seconds": bq_duration_sec,
        "total_bytes_processed": total_bytes_processed,
        "total_bytes_billed": total_bytes_billed,
        "slot_millis": slot_millis,
        "cache_hit": cache_hit,
        "preview_entries": preview_entries,
    }


def run_bigquery_import_file(
    file_path: Optional[str | Path] = None,
    destination_table: str = "",
    has_headers: bool = True,
    sheet_name: Optional[str] = None,
    schema_mode: str = "auto",
    manual_schema: Optional[List[Dict[str, Any]]] = None,
    project_id: Optional[str] = None,
    client: Optional[Any] = None,
    csv_path: Optional[str | Path] = None,
    **kwargs,
) -> Dict[str, Any]:
    """Import a local CSV or XLSX file into BigQuery with auto or manual schema.

    Parameters:
        file_path: Path to the local CSV or XLSX file.
        destination_table: BigQuery table reference (e.g. 'project-id.dataset_id.table_id').
        has_headers: Whether the source file has a header row for column names.
        sheet_name: Worksheet name if importing an Excel (.xlsx) file.
        schema_mode: 'auto' for BigQuery autodetect, or 'manual' to apply manual_schema.
        manual_schema: List of dicts [{'name': '...', 'type': '...', 'mode': '...'}].
        project_id: Optional GCP project ID override.
        client: Optional pre-configured bigquery.Client.
        csv_path: Optional backwards-compatible alias for file_path.

    Returns:
        Dictionary with status, destination_table, row_count, project_id.
    """
    from reporting_app.core.sql_parser import clean_table_name
    import pandas as pd

    actual_path = file_path or csv_path
    if not actual_path:
        raise ValueError("file_path or csv_path must be provided.")

    file_p = Path(actual_path)
    if not file_p.exists():
        raise FileNotFoundError(f"Import file not found: {file_p}")

    clean_dest = clean_table_name(destination_table)
    parts = clean_dest.split(".")
    if len(parts) == 1 and clean_dest:
        try:
            from reporting_app.persistence.database import DatabaseManager
            from reporting_app.persistence.repository import Repository
            repo = Repository(DatabaseManager())
            wb = repo.get_workbench_dataset().strip()
            if wb:
                clean_dest = f"{wb.rstrip('.')}.{clean_dest}"
                parts = clean_dest.split(".")
        except Exception:
            pass

    if not project_id:
        if len(parts) >= 3:
            project_id = parts[0]
        else:
            try:
                from reporting_app.persistence.database import DatabaseManager
                from reporting_app.persistence.repository import Repository
                repo = Repository(DatabaseManager())
                wb = repo.get_workbench_dataset().strip()
                if wb and "." in wb:
                    project_id = wb.split(".")[0].strip()
            except Exception:
                pass

    if project_id and not os.environ.get("GOOGLE_CLOUD_PROJECT"):
        os.environ["GOOGLE_CLOUD_PROJECT"] = project_id

    bq_schema = None
    if schema_mode == "manual" and manual_schema:
        bq_schema = [
            bigquery.SchemaField(
                name=f["name"].strip(),
                field_type=f.get("type", "STRING").upper(),
                mode=f.get("mode", "NULLABLE").upper(),
                description=f.get("description") or None,
            )
            for f in manual_schema
            if f.get("name") and f["name"].strip()
        ]

    ext = file_p.suffix.lower()

    if ext in (".xlsx", ".xls"):
        # Excel file import using pandas and openpyxl
        sheet = sheet_name or 0
        df = pd.read_excel(file_p, sheet_name=sheet, header=0 if has_headers else None, engine="openpyxl")
        if not has_headers:
            if bq_schema and len(bq_schema) == len(df.columns):
                df.columns = [f.name for f in bq_schema]
            else:
                df.columns = [f"col_{i+1}" for i in range(len(df.columns))]
        else:
            df.columns = [str(c).strip() for c in df.columns]

        if bq_schema:
            # Reorder and align columns to match bq_schema
            existing_cols = {str(c).strip().lower(): c for c in df.columns}
            aligned_df = pd.DataFrame(index=df.index)
            for f in bq_schema:
                col_name = f.name.strip()
                match_col = col_name if col_name in df.columns else existing_cols.get(col_name.lower())
                if match_col is not None:
                    aligned_df[col_name] = df[match_col]
                else:
                    aligned_df[col_name] = None
            df = aligned_df

            # Cast each column to the required BigQuery type for pyarrow / bigquery
            for field in bq_schema:
                col = field.name
                ftype = field.field_type.upper()
                if ftype == "DATE":
                    df[col] = pd.to_datetime(df[col], errors="coerce").dt.date
                elif ftype in ("DATETIME", "TIMESTAMP"):
                    df[col] = pd.to_datetime(df[col], errors="coerce")
                elif ftype in ("INTEGER", "INT64"):
                    df[col] = pd.to_numeric(df[col], errors="coerce").astype("Int64")
                elif ftype in ("FLOAT", "FLOAT64", "NUMERIC", "BIGNUMERIC"):
                    df[col] = pd.to_numeric(df[col], errors="coerce").astype("Float64")
                elif ftype in ("BOOLEAN", "BOOL"):
                    df[col] = df[col].map({
                        True: True, False: False,
                        "True": True, "False": False,
                        "true": True, "false": False,
                        1: True, 0: False,
                        "1": True, "0": False,
                        "TRUE": True, "FALSE": False
                    }).astype("boolean")
                elif ftype in ("STRING", "BYTES"):
                    s = df[col].copy()
                    mask = s.isna()
                    s = s.astype(str)
                    s[mask] = None
                    df[col] = s.astype("string")
        else:
            # Auto-detect mode: Ensure Excel dates are treated as DATE instead of TIMESTAMP
            for col in df.columns:
                if pd.api.types.is_datetime64_any_dtype(df[col]):
                    non_null = df[col].dropna()
                    if (
                        not non_null.empty
                        and (non_null.dt.hour == 0).all()
                        and (non_null.dt.minute == 0).all()
                        and (non_null.dt.second == 0).all()
                        and (non_null.dt.microsecond == 0).all()
                    ):
                        df[col] = df[col].dt.date

        job_config = bigquery.LoadJobConfig(
            schema=bq_schema if bq_schema else None,
            autodetect=False if bq_schema else True,
            write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE,
        )

        logger.info(f"Loading Excel sheet '{sheet}' from {file_p} into BigQuery table {clean_dest}")
        active_client = client
        try:
            active_client, job = run_with_bigquery_auth_retry(
                project_id,
                lambda cli: (
                    cli,
                    cli.load_table_from_dataframe(
                        df, clean_dest, job_config=job_config, project=project_id, timeout=DEFAULT_BQ_QUERY_TIMEOUT
                    ),
                ),
                explicit_client=client,
                client_factory=bigquery.Client,
            )
            client = active_client
        except Exception as e:
            raise RuntimeError(format_bigquery_error(e, project_id)) from e

        on_job_created = kwargs.get("on_job_created")
        if callable(on_job_created):
            try:
                on_job_created(job)
            except Exception as e:
                logger.debug(f"on_job_created callback error: {e}")
        try:
            job.result(timeout=DEFAULT_BQ_JOB_RESULT_TIMEOUT)
        except Exception as e:
            invalidate_on_auth_error(e)
            raise RuntimeError(format_bigquery_error(e, project_id)) from e
    else:
        # CSV file import
        job_config = bigquery.LoadJobConfig(
            source_format=bigquery.SourceFormat.CSV,
            schema=bq_schema if bq_schema else None,
            autodetect=False if bq_schema else True,
            skip_leading_rows=1 if has_headers else 0,
            write_disposition=bigquery.WriteDisposition.WRITE_TRUNCATE,
        )

        logger.info(f"Loading CSV {file_p} into BigQuery table {clean_dest} (Headers: {has_headers}, Schema: {schema_mode})")
        with open(file_p, "rb") as source_file:
            def _load_csv(cli: Any) -> Tuple[Any, Any]:
                source_file.seek(0)
                loaded_job = cli.load_table_from_file(
                    source_file, clean_dest, job_config=job_config, project=project_id, timeout=DEFAULT_BQ_QUERY_TIMEOUT
                )
                return cli, loaded_job

            try:
                active_client, job = run_with_bigquery_auth_retry(
                    project_id,
                    _load_csv,
                    explicit_client=client,
                    client_factory=bigquery.Client,
                )
                client = active_client
            except Exception as e:
                raise RuntimeError(format_bigquery_error(e, project_id)) from e

            on_job_created = kwargs.get("on_job_created")
            if callable(on_job_created):
                try:
                    on_job_created(job)
                except Exception as e:
                    logger.debug(f"on_job_created callback error: {e}")
            try:
                job.result(timeout=DEFAULT_BQ_JOB_RESULT_TIMEOUT)
            except Exception as e:
                invalidate_on_auth_error(e)
                raise RuntimeError(format_bigquery_error(e, project_id)) from e

    row_count = None
    try:
        table = client.get_table(clean_dest)
        row_count = table.num_rows
    except Exception as e:
        logger.debug(f"Could not fetch table num_rows: {e}")

    job_started_iso = job.started.isoformat() if getattr(job, "started", None) else None
    job_ended_iso = job.ended.isoformat() if getattr(job, "ended", None) else None
    duration_sec = 0.0
    if getattr(job, "started", None) and getattr(job, "ended", None):
        duration_sec = (job.ended - job.started).total_seconds()

    return {
        "status": "SUCCESS",
        "destination_table": clean_dest,
        "row_count": row_count,
        "project_id": project_id,
        "file_path": str(file_p),
        "job_started": job_started_iso,
        "job_ended": job_ended_iso,
        "duration_seconds": duration_sec,
        "total_bytes_processed": getattr(job, "total_bytes_processed", None),
        "total_bytes_billed": getattr(job, "total_bytes_billed", None),
    }


# Backwards-compatible alias
run_bigquery_import_csv = run_bigquery_import_file