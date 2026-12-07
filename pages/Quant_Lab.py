import io
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import statsmodels.api as sm
import streamlit as st
from fpdf import FPDF
from scipy import stats
from statsmodels.stats.diagnostic import acorr_breusch_godfrey, het_breuschpagan
from statsmodels.stats.outliers_influence import variance_inflation_factor
from statsmodels.stats.stattools import durbin_watson, jarque_bera
from statsmodels.tsa.arima.model import ARIMA
from statsmodels.tsa.stattools import adfuller

sys.path.append(str(Path(__file__).parent.parent))
from theme import apply_finance_theme

st.set_page_config(page_title="Quant Lab", page_icon="📐", layout="wide")
apply_finance_theme()

ACCENT, WARN = "#00D4AA", "#FFB020"


def style(fig, height=380):
    fig.update_layout(template="plotly_dark", height=height,
                      paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
                      margin=dict(l=10, r=10, t=45, b=10))
    return fig


@st.cache_data
def load_csv(file) -> pd.DataFrame:
    if file.name.lower().endswith((".xlsx", ".xls")):
        return pd.read_excel(file)
    try:
        df = pd.read_csv(file, sep=None, engine="python", encoding="utf-8-sig")
    except UnicodeDecodeError:
        file.seek(0)
        df = pd.read_csv(file, sep=None, engine="python", encoding="latin-1")
    df.columns = df.columns.astype(str).str.strip()
    for col in df.select_dtypes(exclude=["number", "bool", "datetime"]).columns:
        text = df[col].astype("string").str.strip()
        text = text.mask(text.isin(["", "-", "NA", "N/A", "null"]))
        filled = text.notna().sum()
        if filled == 0:
            continue
        nums = pd.to_numeric(text.str.replace(",", "", regex=False).str.rstrip("%"), errors="coerce")
        if nums.notna().sum() >= 0.9 * filled:
            df[col] = nums.astype(float)
            continue
        
        dates = pd.to_datetime(text, errors="coerce", format="ISO8601")
        if dates.notna().sum() < 0.9 * filled:
            dates = pd.to_datetime(text, errors="coerce", format="mixed", dayfirst=True)
        df[col] = dates if dates.notna().sum() >= 0.9 * filled else text.astype(object)
    return df


def transform(data: pd.DataFrame, mode: str) -> pd.DataFrame:
    if mode == "Simple returns":
        out = data.pct_change(fill_method=None)
    elif mode == "Log returns":
        out = np.log(data.where(data > 0)).diff()
    elif mode == "First difference":
        out = data.diff()
    else:
        out = data
    return out.replace([np.inf, -np.inf], np.nan)


def describe(data: pd.DataFrame) -> pd.DataFrame:
    rows = {}
    for col in data:
        x = data[col].dropna()
        if len(x) < 3:
            continue
        varies = x.nunique() > 1
        rows[col] = {
            "N": len(x), "Missing": int(data[col].isna().sum()),
            "Mean": x.mean(), "Median": x.median(), "Std dev": x.std(),
            "Min": x.min(), "5%": x.quantile(0.05), "25%": x.quantile(0.25),
            "75%": x.quantile(0.75), "95%": x.quantile(0.95), "Max": x.max(),
            "Skew": x.skew(), "Excess kurtosis": x.kurt(),
            "Jarque-Bera p": stats.jarque_bera(x).pvalue if varies else np.nan,
        }
    return pd.DataFrame(rows).T


def download(label, df, name):
    st.download_button(label, df.to_csv().encode(), name, "text/csv", key=name)


SAVED = ("date_col", "mode", "f_", "v_", "reg_", "ry", "rx", "window", "ts", "corr_", "out_",
         "capm_", "pf_", "ev_", "ar_")


def restore_session():
    file = st.session_state.get("session_file")
    if file is None:
        return
    try:
        saved = json.loads(file.getvalue())
        for key, value in saved.items():
            if key.startswith(SAVED):
                st.session_state[key] = value
    except (ValueError, AttributeError):
        st.session_state["session_error"] = True


def pdf_report(tables) -> bytes:
    pdf = FPDF(orientation="L")
    pdf.set_auto_page_break(True, 12)
    clean = lambda v: str(v).encode("latin-1", "replace").decode("latin-1")
    for name, table in tables.items():
        pdf.add_page()
        pdf.set_font("Helvetica", "B", 14)
        pdf.cell(0, 10, clean(name), new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("Helvetica", size=8)
        flat = table.reset_index()
        # wide tables are split into blocks of columns
        for start in range(1, max(flat.shape[1], 2), 7):
            part = flat.iloc[:60, [0] + list(range(start, min(start + 7, flat.shape[1])))]
            with pdf.table() as grid:
                grid.row([clean(c)[:28] for c in part.columns])
                for values in part.itertuples(index=False):
                    grid.row([(f"{v:.5g}" if isinstance(v, float) else clean(v))[:28] for v in values])
            pdf.ln(4)
    return bytes(pdf.output())


def excel_report(tables) -> bytes:
    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        for name, table in tables.items():
            table.to_excel(writer, sheet_name=name[:31])
    return buffer.getvalue()


report = {}

st.title("📐 Quant Lab")
st.caption("Upload any CSV to run descriptive statistics, correlations, regressions and time-series tests.")

upload = st.file_uploader(
    "Upload CSV or Excel files",
    type=["csv", "txt", "tsv", "xlsx", "xls"],
    accept_multiple_files=True
)

if not upload:
    st.info("Upload one or more files to begin.")
    st.stop()

try:
    frames = []

    for file in upload:
        file_df = load_csv(file)

        if file_df is None or file_df.empty:
            st.warning(f"Skipping empty file: {file.name}")
            continue

        file_df["_Source File"] = file.name
        frames.append(file_df)

    if not frames:
        st.error("No valid data found in uploaded files.")
        st.stop()

    df = pd.concat(frames, ignore_index=True, sort=False)

except Exception as exc:
    st.error(f"Could not read uploaded files: {exc}")
    st.stop()

# Make sure the DataFrame exists before using it
if df is None or df.empty:
    st.error("The uploaded file is empty.")
    st.stop()


with st.sidebar:
    st.header("Saved session")
    st.file_uploader("Load settings (.json)", type=["json"], key="session_file", on_change=restore_session)
    if st.session_state.pop("session_error", False):
        st.error("That settings file could not be read.")
    st.header("Data settings")
    date_cols = df.select_dtypes("datetime").columns.tolist()
    date_col = st.selectbox("Date column (sorts the data)", ["None"] + date_cols,
                            index=1 if date_cols else 0, key="date_col")
    for col in df.select_dtypes(object).columns:
        if 1 < df[col].nunique() <= 5000:
            if st.checkbox(f"Filter by {col}", key=f"f_{col}"):
                value = st.selectbox(col, sorted(df[col].dropna().unique()), key=f"v_{col}")
                df = df[df[col] == value]
    mode = st.selectbox("Transform", ["Levels", "Simple returns", "Log returns", "First difference"],
                        key="mode", help="Returns and differences need data ordered in time, one asset per column.")

if date_col != "None":
    df = df.dropna(subset=[date_col]).sort_values(date_col)
    if df[date_col].duplicated().any():
        st.warning("Some dates repeat. If the file holds several symbols, filter to one in the sidebar "
                   "before using returns, rolling or time-series tools.")
    df = df.set_index(date_col)
else:
    df = df.reset_index(drop=True)

numeric = df.select_dtypes("number")
if numeric.empty:
    st.error("No numeric columns found.")
    st.stop()
data = transform(numeric.astype(float), mode)

(tab_data, tab_stats, tab_out, tab_corr, tab_reg, tab_roll, tab_capm, tab_pf, tab_ev, tab_ts,
 tab_rep) = st.tabs(["Data", "Statistics", "Outliers", "Correlation", "Regression", "Rolling",
                     "CAPM", "Portfolio", "Event study", "Time series", "Reports"])

with tab_data:
    a, b, c = st.columns(3)
    a.metric("Rows", f"{len(df):,}")
    b.metric("Numeric columns", numeric.shape[1])
    c.metric("Missing cells", f"{int(df.isna().sum().sum()):,}")
    st.dataframe(df.head(500))
    st.dataframe(pd.DataFrame({"Type": df.dtypes.astype(str), "Missing": df.isna().sum(),
                               "Unique": df.nunique()}))
    st.subheader("Validation")
    issues = []
    if df.reset_index().duplicated().any():
        issues.append(f"{int(df.reset_index().duplicated().sum())} duplicate rows")
    issues += [f"{c}: over 20% missing" for c in df.columns if df[c].isna().mean() > 0.2]
    issues += [f"{c}: constant value" for c in df.columns if df[c].nunique() <= 1]
    if date_col == "None":
        issues.append("No date column selected: time-based results assume rows are already in order")
    for issue in issues:
        st.warning(issue)
    if not issues:
        st.success("No problems found.")

with tab_stats:
    table = describe(data)
    if table.empty:
        st.warning("Not enough observations.")
    else:
        st.dataframe(table.style.format("{:,.4g}"))
        download("Export statistics", table, "statistics.csv")
        report["Statistics"] = table
        col = st.selectbox("Distribution of", table.index)
        left, right = st.columns(2)
        left.plotly_chart(style(px.histogram(data, x=col, nbins=60, marginal="box",
                                             color_discrete_sequence=[ACCENT], title="Histogram")))
        (q, v), (slope, icpt, _) = stats.probplot(data[col].dropna(), dist="norm")
        qq = go.Figure([go.Scatter(x=q, y=v, mode="markers", marker_color=ACCENT, name="Data"),
                        go.Scatter(x=q, y=slope * q + icpt, line_color=WARN, name="Normal")])
        right.plotly_chart(style(qq.update_layout(title="Q-Q plot")))

with tab_out:
    a, b = st.columns(2)
    out_col = a.selectbox("Column", data.columns, key="out_col")
    rule = b.radio("Rule", ["IQR (1.5x)", "Z-score (3)", "Robust z (3.5)"], horizontal=True, key="out_rule")
    x = data[out_col].dropna()
    if rule.startswith("IQR"):
        q1, q3 = x.quantile([0.25, 0.75])
        flag = (x < q1 - 1.5 * (q3 - q1)) | (x > q3 + 1.5 * (q3 - q1))
    elif rule.startswith("Z"):
        flag = (x - x.mean()).abs() > 3 * x.std()
    else:
        mad = (x - x.median()).abs().median()
        flag = 0.6745 * (x - x.median()).abs() > 3.5 * mad if mad > 0 else x != x
    st.metric("Outliers", f"{int(flag.sum())} of {len(x)}")
    st.plotly_chart(style(px.scatter(x=x.index, y=x, color=np.where(flag, "Outlier", "Normal"),
                                     color_discrete_map={"Outlier": WARN, "Normal": ACCENT},
                                     labels={"x": "", "y": out_col})))
    st.dataframe(x[flag].to_frame())
    if flag.any():
        report["Outliers"] = x[flag].to_frame()

with tab_corr:
    if data.shape[1] < 2:
        st.info("Need at least two numeric columns.")
    else:
        cols = st.multiselect("Columns", data.columns.tolist(), data.columns[:10].tolist(), key="corr_cols")
        method = st.radio("Method", ["pearson", "spearman", "kendall"], horizontal=True, key="corr_method")
        if len(cols) >= 2:
            corr = data[cols].corr(method=method)
            st.plotly_chart(style(px.imshow(corr, text_auto=".2f", zmin=-1, zmax=1,
                                            color_continuous_scale="RdBu_r"), 550))
            download("Export matrix", corr, "correlation.csv")
            report["Correlation"] = corr

with tab_reg:
    if data.shape[1] < 2:
        st.info("Need at least two numeric columns.")
    else:
        y_col = st.selectbox("Dependent variable (Y)", data.columns, key="reg_y")
        x_cols = st.multiselect("Independent variables (X)", [c for c in data.columns if c != y_col], key="reg_x")
        left, mid, right = st.columns(3)
        errors = left.selectbox("Standard errors", ["Classical", "Robust (HC3)", "Newey-West (HAC)"], key="reg_se")
        lag = mid.number_input("Lag X by n rows", 0, 250, 0, key="reg_lag")
        constant = right.checkbox("Include intercept", True, key="reg_const")

        if not x_cols:
            st.info("Pick at least one X variable.")
        else:
            X = data[x_cols].shift(int(lag))
            model_data = pd.concat([data[y_col], X], axis=1).dropna()
            y, X = model_data[y_col], model_data[x_cols]
            if constant:
                X = sm.add_constant(X, has_constant="add")
            if len(y) < X.shape[1] + 8:
                st.error(f"Only {len(y)} complete rows, too few for this model.")
            elif y.nunique() < 2 or np.linalg.matrix_rank(X) < X.shape[1]:
                st.error("Y is constant, or the X variables are constant or perfectly collinear.")
            else:
                nw_lags = int(4 * (len(y) / 100) ** (2 / 9))
                kwargs = {"Classical": {},
                          "Robust (HC3)": {"cov_type": "HC3"},
                          "Newey-West (HAC)": {"cov_type": "HAC", "cov_kwds": {"maxlags": nw_lags}}}[errors]
                ols = sm.OLS(y, X)
                fit, base = ols.fit(**kwargs), ols.fit()

                m = st.columns(5)
                m[0].metric("R²", f"{fit.rsquared:.4f}")
                m[1].metric("Adj. R²", f"{fit.rsquared_adj:.4f}")
                m[2].metric("F-test p", f"{float(fit.f_pvalue):.3g}")
                m[3].metric("Std error", f"{np.sqrt(base.scale):.4g}")
                m[4].metric("Observations", f"{int(fit.nobs):,}")

                ci = fit.conf_int()
                coef = pd.DataFrame({"Coefficient": fit.params, "Std error": fit.bse,
                                     "t-stat": fit.tvalues, "p-value": fit.pvalues,
                                     "CI 2.5%": ci[0], "CI 97.5%": ci[1]})
                st.subheader("Coefficients")
                st.dataframe(coef.style.format("{:.5g}"))
                download("Export coefficients", coef, "coefficients.csv")
                report["Coefficients"] = coef
                summary = {"Y": y_col, "X": ", ".join(x_cols), "Transform": mode, "Lag": int(lag),
                           "R2": fit.rsquared, "Adj R2": fit.rsquared_adj, "AIC": fit.aic,
                           "BIC": fit.bic, "N": int(fit.nobs)}
                report["Model"] = pd.DataFrame({"Value": {k: str(v) for k, v in summary.items()}})
                if st.button("Add model to comparison"):
                    st.session_state.setdefault("models", []).append(summary)

                left, right = st.columns(2)
                if len(x_cols) == 1:
                    x = model_data[x_cols[0]]
                    line_x = np.linspace(x.min(), x.max(), 100)
                    slope = fit.params[x_cols[0]]
                    icpt = fit.params.get("const", 0.0)
                    fig = go.Figure([go.Scatter(x=x, y=y, mode="markers", marker_color=ACCENT, name="Data"),
                                     go.Scatter(x=line_x, y=icpt + slope * line_x, line_color=WARN, name="Fit")])
                    fig.update_layout(title="Scatter and fit", xaxis_title=x_cols[0], yaxis_title=y_col)
                else:
                    fig = px.scatter(x=fit.fittedvalues, y=y, labels={"x": "Fitted", "y": "Actual"},
                                     title="Actual vs fitted", color_discrete_sequence=[ACCENT])
                left.plotly_chart(style(fig))
                res = px.scatter(x=fit.fittedvalues, y=fit.resid, labels={"x": "Fitted", "y": "Residual"},
                                 title="Residuals vs fitted", color_discrete_sequence=[ACCENT])
                res.add_hline(y=0, line_color=WARN)
                right.plotly_chart(style(res))
                st.plotly_chart(style(px.line(x=y.index, y=fit.resid, title="Residuals in order",
                                              labels={"x": "", "y": "Residual"},
                                              color_discrete_sequence=[ACCENT]), 280))

                st.subheader("Diagnostics")
                checks = [("Durbin-Watson", durbin_watson(fit.resid), "Near 2 means little autocorrelation"),
                          ("Jarque-Bera p", jarque_bera(fit.resid)[1], "Below 0.05: residuals not normal")]
                if constant:
                    checks.append(("Breusch-Pagan p", het_breuschpagan(base.resid, X)[1],
                                   "Below 0.05: heteroskedasticity, use HC3 or HAC"))
                    checks.append(("Breusch-Godfrey p", acorr_breusch_godfrey(base, nlags=min(5, len(y) // 5))[1],
                                   "Below 0.05: autocorrelation, use HAC for time series"))
                diag = pd.DataFrame(checks, columns=["Test", "Value", "How to read"])
                report["Diagnostics"] = diag.set_index("Test")
                st.dataframe(diag, hide_index=True)
                if constant and len(x_cols) > 1:
                    vif = pd.DataFrame({"VIF": [variance_inflation_factor(X.values, i)
                                                for i in range(1, X.shape[1])]}, index=x_cols)
                    st.caption("VIF above 10 suggests serious multicollinearity.")
                    st.dataframe(vif.style.format("{:.2f}"))
                    report["VIF"] = vif
                with st.expander("Full statsmodels summary"):
                    st.text(fit.summary().as_text())
                out = model_data.assign(fitted=fit.fittedvalues, residual=fit.resid)
                download("Export fitted values and residuals", out, "residuals.csv")

    if st.session_state.get("models"):
        st.subheader("Model comparison")
        models = pd.DataFrame(st.session_state["models"])
        st.dataframe(models)
        st.caption("Compare AIC and BIC only between models with the same Y, transform and rows; lower is better.")
        report["Model comparison"] = models
        st.button("Clear comparison", on_click=lambda: st.session_state.pop("models", None))

with tab_roll:
    if data.shape[1] < 2 or len(data) < 20:
        st.info("Need two numeric columns and at least 20 rows.")
    else:
        a, b = st.columns(2)
        ry = a.selectbox("Asset (Y)", data.columns, key="ry")
        rx = b.selectbox("Benchmark (X)", [c for c in data.columns if c != ry], key="rx")
        window = st.slider("Window (rows)", 10, min(500, len(data) - 1), min(60, len(data) // 2), key="window")
        pair = data[[ry, rx]].dropna()
        if len(pair) < window:
            st.warning("Not enough complete rows for this window.")
        else:
            roll = pair[ry].rolling(window)
            beta = roll.cov(pair[rx]) / pair[rx].rolling(window).var()
            corr = roll.corr(pair[rx])
            for series, title in [(beta, "Rolling beta"), (corr, "Rolling correlation")]:
                st.plotly_chart(style(px.line(x=pair.index, y=series.replace([np.inf, -np.inf], np.nan),
                                              title=title, labels={"x": "", "y": ""},
                                              color_discrete_sequence=[ACCENT]), 300))
            if mode == "Levels":
                st.caption("Beta is usually measured on returns. Change Transform in the sidebar.")

def to_returns(cols, is_prices):
    frame = numeric[cols].astype(float)
    if is_prices:
        frame = frame.where(frame > 0).pct_change(fill_method=None)
    return frame.replace([np.inf, -np.inf], np.nan).dropna()


PERIODS = {"Daily": 252, "Weekly": 52, "Monthly": 12}
names = numeric.columns.tolist()

with tab_capm:
    st.caption("Uses the raw columns; the sidebar transform does not apply here.")
    if len(names) < 2:
        st.info("Need an asset column and a market column.")
    else:
        a, b, c, d = st.columns(4)
        asset = a.selectbox("Asset", names, key="capm_asset")
        market = b.selectbox("Market", names, index=1, key="capm_market")
        freq = c.selectbox("Frequency", list(PERIODS), key="capm_freq")
        rf = d.number_input("Risk-free % a year", 0.0, 30.0, 6.5, key="capm_rf") / 100
        prices = st.checkbox("These columns are prices (untick if decimal returns)", True, key="capm_prices")
        if asset == market:
            st.info("Pick two different columns.")
        else:
            n = PERIODS[freq]
            r = to_returns([asset, market], prices) - rf / n
            if len(r) < 20 or r[market].nunique() < 2:
                st.info("Need at least 20 varying return observations.")
            else:
                capm = sm.OLS(r[asset], sm.add_constant(r[market])).fit(cov_type="HC3")
                beta, alpha = capm.params[market], capm.params["const"]
                te = (r[asset] - r[market]).std() * np.sqrt(n)
                result = {"Beta": beta, "Alpha (annualised)": alpha * n, "Alpha p-value": capm.pvalues["const"],
                          "R2": capm.rsquared,
                          "Sharpe": r[asset].mean() / r[asset].std() * np.sqrt(n),
                          "Treynor": r[asset].mean() * n / beta,
                          "Tracking error": te,
                          "Information ratio": (r[asset] - r[market]).mean() * n / te if te > 0 else np.nan,
                          "CAPM expected return": rf + beta * r[market].mean() * n}
                table = pd.DataFrame({"Value": result})
                st.dataframe(table.style.format("{:.4f}"))
                report["CAPM"] = table
                st.plotly_chart(style(px.scatter(r, x=market, y=asset, title="Excess returns",
                                                 color_discrete_sequence=[ACCENT]).add_scatter(
                    x=r[market], y=capm.fittedvalues, mode="lines", name="CAPM line", line_color=WARN)))

with tab_pf:
    st.caption("One column per asset. Weights are rebalanced every period.")
    assets = st.multiselect("Assets", names, key="pf_assets")
    a, b, c = st.columns(3)
    freq = a.selectbox("Frequency", list(PERIODS), key="pf_freq")
    rf = b.number_input("Risk-free % a year", 0.0, 30.0, 6.5, key="pf_rf") / 100
    prices = c.checkbox("Columns are prices", True, key="pf_prices")
    text = st.text_input("Weights, comma separated (blank means equal)", key="pf_weights")
    if len(assets) >= 2:
        r = to_returns(assets, prices)
        try:
            w = np.array([float(v) for v in text.split(",")]) if text.strip() else np.ones(len(assets))
        except ValueError:
            w = np.array([])
        if len(w) != len(assets) or not np.isfinite(w).all() or w.sum() <= 0 or (w < 0).any():
            st.error("Enter one non-negative weight per asset.")
        elif len(r) < 20:
            st.info("Need at least 20 complete return rows.")
        else:
            w, n = w / w.sum(), PERIODS[freq]
            port = r @ w
            wealth = (1 + port).cumprod()
            var95 = port.quantile(0.05)
            vol = port.std() * np.sqrt(n)
            result = {"Annual return (mean)": port.mean() * n, "Annual volatility": vol,
                      "Sharpe": (port.mean() * n - rf) / vol,
                      "Max drawdown": (wealth / wealth.cummax().clip(lower=1) - 1).min(),
                      "VaR 95% (1 period, loss)": -var95,
                      "Expected shortfall 95%": -port[port <= var95].mean()}
            table = pd.DataFrame({"Value": result})
            st.dataframe(table.style.format("{:.4f}"))
            report["Portfolio"] = table
            report["Weights"] = pd.DataFrame({"Weight": w}, index=assets)
            st.plotly_chart(style(px.line(x=wealth.index, y=wealth, title="Growth of 1",
                                          labels={"x": "", "y": ""}, color_discrete_sequence=[ACCENT])))
            sims = np.random.default_rng(0).dirichlet(np.ones(len(assets)), 3000)
            mu, cov = r.mean().values * n, r.cov().values * n
            risk = np.sqrt(np.einsum("ij,jk,ik->i", sims, cov, sims))
            ret = sims @ mu
            sharpe = (ret - rf) / risk
            best = sharpe.argmax()
            fig = px.scatter(x=risk, y=ret, color=sharpe, title="Random long-only portfolios",
                             labels={"x": "Volatility", "y": "Return", "color": "Sharpe"})
            fig.add_scatter(x=[risk[best]], y=[ret[best]], mode="markers", name="Best sampled",
                            marker=dict(size=16, symbol="star", color=WARN))
            st.plotly_chart(style(fig, 450))
            st.write("Highest-Sharpe weights in this sample (in-sample, not a forecast):")
            st.dataframe(pd.DataFrame({"Weight": sims[best]}, index=assets).style.format("{:.1%}"))
    else:
        st.info("Pick at least two assets.")

with tab_ev:
    st.caption("Market-model event study. Needs a date column, a stock and a market index.")
    if date_col == "None" or len(names) < 2 or df.index.duplicated().any():
        st.info("Select a date column with unique dates (filter to one symbol) and have two numeric columns.")
    else:
        a, b = st.columns(2)
        asset = a.selectbox("Stock", names, key="ev_asset")
        market = b.selectbox("Market", names, index=1, key="ev_market")
        prices = st.checkbox("Columns are prices", True, key="ev_prices")
        event = st.text_input("Event date (YYYY-MM-DD)", key="ev_date")
        a, b, c = st.columns(3)
        est = a.number_input("Estimation rows", 30, 1000, 120, key="ev_est")
        before = b.number_input("Rows before event", 0, 60, 5, key="ev_before")
        after = c.number_input("Rows after event", 0, 60, 5, key="ev_after")
        when = pd.to_datetime(event, format="%Y-%m-%d", errors="coerce")
        if asset == market or pd.isna(when):
            st.info("Pick two different columns and enter an event date.")
        else:
            r = to_returns([asset, market], prices)
            pos = r.index.searchsorted(when)
            start, end = pos - int(before), pos + int(after) + 1
            if start - int(est) < 0 or end > len(r):
                st.error("Not enough data around that date. Reduce the windows or choose another date.")
            else:
                train, window = r.iloc[start - int(est):start], r.iloc[start:end]
                mm = sm.OLS(train[asset], sm.add_constant(train[market])).fit()
                ar = window[asset] - (mm.params["const"] + mm.params[market] * window[market])
                car = ar.cumsum()
                t = ar.sum() / (np.sqrt(mm.scale * len(ar)))
                p = 2 * stats.t.sf(abs(t), mm.df_resid)
                a, b, c = st.columns(3)
                a.metric("CAR", f"{car.iloc[-1]:.2%}")
                b.metric("t-stat", f"{t:.2f}")
                c.metric("p-value", f"{p:.4f}")
                table = pd.DataFrame({"Abnormal return": ar, "CAR": car})
                st.dataframe(table.style.format("{:.4%}"))
                st.plotly_chart(style(px.line(table, y="CAR", markers=True, color_discrete_sequence=[ACCENT])))
                report["Event study"] = table
                st.caption("Event day is the first trading row on or after the date. The t-test is a simple one.")

with tab_ts:
    col = st.selectbox("Series", data.columns, key="ts")
    series = data[col].dropna()
    st.plotly_chart(style(px.line(x=series.index, y=series, title=col, labels={"x": "", "y": ""},
                                  color_discrete_sequence=[ACCENT])))
    if len(series) < 20 or series.nunique() < 2:
        st.info("Need at least 20 varying observations.")
    else:
        stat, p = adfuller(series, autolag="AIC")[:2]
        a, b = st.columns(2)
        a.metric("ADF statistic", f"{stat:.3f}")
        b.metric("ADF p-value", f"{p:.4f}")
        st.caption("Unit root rejected: looks stationary." if p < 0.05 else
                   "Cannot reject a unit root: try returns or differences before regressing.")
        lags = min(30, len(series) // 4)
        acf = [series.autocorr(k) for k in range(1, lags + 1)]
        fig = px.bar(x=list(range(1, lags + 1)), y=acf, title="Autocorrelation",
                     labels={"x": "Lag", "y": "ACF"}, color_discrete_sequence=[ACCENT])
        bound = 1.96 / np.sqrt(len(series))
        fig.add_hline(y=bound, line_dash="dot", line_color=WARN)
        fig.add_hline(y=-bound, line_dash="dot", line_color=WARN)
        st.plotly_chart(style(fig, 300))

        st.subheader("ARIMA forecast")
        a, b, c, d = st.columns(4)
        order = (a.number_input("p", 0, 5, 1, key="ar_p"), b.number_input("d", 0, 2, 0, key="ar_d"),
                 c.number_input("q", 0, 5, 0, key="ar_q"))
        steps = d.number_input("Steps ahead", 1, 60, 10, key="ar_steps")
        try:
            model = ARIMA(series.to_numpy(), order=tuple(int(v) for v in order)).fit()
            pred = model.get_forecast(int(steps))
            band = np.asarray(pred.conf_int())
            forecast = pd.DataFrame({"Forecast": pred.predicted_mean, "Low 95%": band[:, 0],
                                     "High 95%": band[:, 1]}, index=range(1, int(steps) + 1))
            history = series.to_numpy()[-150:]
            fig = go.Figure(go.Scatter(x=np.arange(-len(history) + 1, 1), y=history, name="History",
                                       line_color=ACCENT))
            for name in forecast:
                fig.add_scatter(x=forecast.index, y=forecast[name], name=name,
                                line=dict(color=WARN, dash="solid" if name == "Forecast" else "dot"))
            st.plotly_chart(style(fig))
            st.dataframe(forecast)
            st.caption(f"AIC {model.aic:.2f}. Rows are treated as evenly spaced.")
            report["ARIMA forecast"] = forecast
        except Exception as exc:
            st.warning(f"ARIMA could not be fitted: {exc}")

with tab_rep:
    st.subheader("Reports")
    st.caption("Includes the results currently shown in the other tabs. PDF tables are capped at 60 rows.")
    if report:
        st.write(", ".join(report))
        a, b = st.columns(2)
        a.download_button("Download Excel report", excel_report(report), "quant_lab_report.xlsx")
        if b.checkbox("Prepare PDF"):
            b.download_button("Download PDF report", pdf_report(report), "quant_lab_report.pdf", "application/pdf")
    else:
        st.info("Run an analysis first.")
    settings = {k: v for k, v in st.session_state.items()
                if k.startswith(SAVED) and isinstance(v, (str, int, float, bool, list))}
    st.download_button("Save analysis session", json.dumps(settings, indent=2), "quant_lab_session.json")
    st.caption("To restore: upload the same data file, then load this JSON in the sidebar.")