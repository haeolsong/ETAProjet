"""김해공항 ETA 예측 대시보드.

수집 현황 · 지연 분석 · 기상 · 모델 성능 · 지연 예측 다섯 화면으로 구성한다.

    streamlit run dashboard/app.py
"""

import sys
from datetime import timedelta
from pathlib import Path

import altair as alt
import pandas as pd
import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from config import DATA_PROCESSED, DATA_RAW, ICAO  # noqa: E402
from train import (  # noqa: E402
    DELAY_THRESHOLD,
    FEATURES_PRE,
    FEATURES_ROT,
    FLIGHT_HIST,
    INTERVAL,
    ORIGIN_WX,
    WARN_PROB,
    fit_interval,
    fit_warning,
    fit_xgb,
    split_by_time,
)

# 검증된 기본 팔레트 (dataviz 지침). 범주형은 고정 순서로만 쓴다.
SERIES = ["#2a78d6", "#eb6834", "#1baf7a", "#eda100", "#e87ba4"]
# 모델명에는 중앙값이 박혀 있어(베이스라인(중앙값 -9분)) 표본마다 문자열이 달라진다.
# 색을 model 에 직접 걸면 domain 이 차트마다 새로 잡혀 같은 모델이 다른 색을 받는다
# (모델 비교에서 초록이던 베이스라인이 성능 추이에서 주황이었다). 계열명에 고정한다.
# 메인 서사인 사전예측이 첫 색(파랑)을 갖는다. 베이스라인은 기준선일 뿐이다.
# 회전편후·지연경고는 11-14 방향 전환 때 추가됐다. 슬롯 4·5 를 이어 붙여 기존 색을 지킨다.
SERIES_ORDER = ["사전예측", "베이스라인", "이륙후", "회전편후", "지연경고"]


def series_of(model: str) -> str:
    """모델명에서 색을 고정할 계열명을 뽑는다."""
    for key in SERIES_ORDER:
        if key in model:
            return key
    return model


def series_scale(present: pd.Series) -> alt.Scale:
    """계열별 색을 고정한다. domain 을 SERIES_ORDER 로 박으면 색은 고정되지만
    데이터에 없는 계열까지 범례에 뜬다(전체 표본에는 이륙후가 없는데 초록 점이
    떴다). 있는 계열만, 순서는 고정해서 담는다."""
    order = [k for k in SERIES_ORDER if k in set(present)]
    return alt.Scale(domain=order, range=[SERIES[SERIES_ORDER.index(k)] for k in order])


DIVERGING = ["#2a78d6", "#f0efec", "#e34948"]  # 조기 ← 정시 → 지연
# 상태색은 예약된 슬롯이라 계열색과 섞지 않는다. 색만으로 뜻을 전하지 않도록
# 범례 라벨과 본문 메시지를 항상 함께 둔다.
STATUS_GOOD, STATUS_WARNING, STATUS_CRITICAL = "#0ca30c", "#fab219", "#d03b3b"
# 축·격자. 밝은 회색을 그대로 쓰면 어두운 테마에서 모눈종이처럼 도드라진다.
# 중간 회색을 낮은 불투명도로 깔아 양쪽 테마에서 모두 뒤로 물린다.
AXIS = "#8a8a87"
# 값 라벨용 중간 회색. 대시보드는 라이트·다크 양쪽에서 열리는데 Streamlit 1.41 은
# 브라우저 테마를 서버에서 알 수 없어(st.context.theme 는 1.44+) 한쪽에 맞추면
# 다른 쪽이 묻힌다(#52514e 는 다크에서 2.38:1). 양쪽 모두 4:1 을 넘는 값을 쓴다.
LABEL = "#7b7b79"

MAX_BACKFILL_DAYS = 3

# 예측 탭의 기본 운항일. 최신 관측일로 두면 항공편이 아직 전처리 전이라 실제값 없이
# 예측만 뜬다. 테스트 구간 안이면서 종일 비·저시정이었던 날로 고정한다.
PREDICT_DEFAULT_DAY = pd.Timestamp("2026-10-20").date()
PREDICT_DEFAULT_HOUR = 19  # 비·시정 4km, 제주발 KE1550 이 이 시각에 도착

# 단계별 시연의 기본 편. 팀원이 직접 탑승한 편이라 발표 사례로 쓴다(짝편이 29분 늦었지만
# 2분 일찍 도착 — 회전편 정보가 예측을 실제 쪽으로 옮기는 장면).
DEMO_DAY = pd.Timestamp("2026-11-11").date()
DEMO_FLIGHT = "LJ616"

METAR_PATH = DATA_PROCESSED / f"metar_{ICAO}.parquet"
DATASET_PATH = DATA_PROCESSED / "dataset.parquet"
METRICS_PATH = DATA_PROCESSED / "metrics.csv"
FLIGHTS_GLOB = "flights_????-??-??.csv"

st.set_page_config(page_title="김해공항 ETA 예측", page_icon="✈️", layout="wide")


def stamp(*paths: Path) -> tuple:
    """파일 수정시각 묶음. 로더에 캐시 키로 넘긴다.

    st.cache_data 는 인자가 같으면 파일이 바뀌어도 캐시된 값을 돌려준다.
    수집기가 매일 04:00 에 돌므로 대시보드를 켜 둔 채 데이터가 갱신되는 일이
    흔하다. 수정시각을 키로 넘겨야 그때 다시 읽는다.
    """
    return tuple(p.stat().st_mtime if p.exists() else None for p in paths)


def raw_stamp() -> tuple:
    """수집 파일 목록과 수정시각. 새 날짜가 들어오면 값이 달라진다."""
    return tuple((f.name, f.stat().st_mtime) for f in sorted(DATA_RAW.glob(FLIGHTS_GLOB)))


# 아래 로더의 key 인자는 캐시 무효화 전용이다. 함수 안에서 쓰지 않는다.
@st.cache_data
def load_metar(key: tuple) -> pd.DataFrame | None:
    return pd.read_parquet(METAR_PATH) if METAR_PATH.exists() else None


@st.cache_data
def load_dataset(key: tuple) -> pd.DataFrame | None:
    return pd.read_parquet(DATASET_PATH) if DATASET_PATH.exists() else None


@st.cache_data
def load_metrics(key: tuple) -> pd.DataFrame | None:
    return pd.read_csv(METRICS_PATH) if METRICS_PATH.exists() else None


@st.cache_resource
def load_predictor(key: tuple):
    """사전예측 모델. train.py 와 같은 분할로 앞쪽 80% 만 학습한다.

    전체로 학습하면 데이터가 있는 날을 고를 때마다 정답을 본 모델이 맞히는 셈이라
    시연이 성능을 부풀린다. 테스트 구간을 남겨 두고 그 시작 시각을 함께 돌려준다.
    """
    train, test = split_by_time(pd.read_parquet(DATASET_PATH), 0.2)  # train.py 기본값
    model, cats = fit_xgb(FEATURES_PRE, train)
    return model, cats, train.delay_minutes.median(), test.sched_time.min()


@st.cache_resource
def load_stage_models(key: tuple, day):
    """단계별 모델을 운항일 전날까지의 자료로만 학습한다. 그날 실적은 보지 않는다.

    고른 편이 학습에 들어 있으면 시연이 성능을 부풀린다. 날짜마다 다시 학습하므로
    처음 고를 때 몇 초 걸리고, 같은 날짜는 캐시된다.
    """
    df = pd.read_parquet(DATASET_PATH)
    train = df[df.sched_time < pd.Timestamp(day)]
    domestic = train[train.dep_delay.notna()]
    # 예측 구간은 학습 마지막 1주로 보정하므로, 그 앞에 맞출 자료가 1주 넘게 있어야 한다.
    span = train.sched_time.max() - train.sched_time.min()
    return {
        "구간": fit_interval(FEATURES_ROT, train) if span > pd.Timedelta(weeks=2) else None,
        "사전예측": fit_xgb(FEATURES_PRE, train),
        "회전편후": fit_xgb(FEATURES_ROT, train),
        "이륙후": fit_xgb([*FEATURES_ROT, "dep_delay"], domestic),
        "경고": fit_warning(FEATURES_ROT, train),
        "median": train.delay_minutes.median(),
    }


@st.cache_data
def load_collection_days(key: tuple) -> pd.DataFrame:
    """운항일별 수집 건수. 파일이 없는 날은 0 으로 채워 구멍을 드러낸다."""
    counts = {}
    for f in sorted(DATA_RAW.glob(FLIGHTS_GLOB)):
        day = pd.to_datetime(f.stem.removeprefix("flights_")).date()
        counts[day] = sum(1 for _ in f.open(encoding="utf-8")) - 1

    if not counts:
        return pd.DataFrame(columns=["date", "n", "status"])

    span = pd.date_range(min(counts), max(counts), freq="D").date
    today = pd.Timestamp.now().date()
    rows = [
        {
            "date": d,
            "n": counts.get(d, 0),
            "status": (
                "수집됨"
                if counts.get(d, 0) > 0
                else ("복구 가능" if (today - d).days <= MAX_BACKFILL_DAYS else "복구 불가")
            ),
        }
        for d in span
    ]
    return pd.DataFrame(rows)


def base(chart: alt.Chart) -> alt.Chart:
    """눈금을 뒤로 물리고 테두리를 없앤다."""
    return chart.configure_axis(
        grid=True,
        gridColor=AXIS,
        gridOpacity=0.22,
        gridWidth=1,
        domainColor=AXIS,
        domainOpacity=0.45,
        tickColor=AXIS,
        tickOpacity=0.45,
    ).configure_view(strokeWidth=0)


def model_bar(
    data: pd.DataFrame, field: str, title: str, fmt: str, sort: str, label_col: str | None = None
) -> alt.Chart:
    """모델별 가로 막대. 값이 작을수록 좋은 지표는 sort='x', 클수록 좋으면 '-x'.

    label_col 을 주면 값 대신 그 열의 문자열을 막대 라벨로 찍는다(비율에 분수를 덧붙일 때).
    """
    # 값 라벨을 막대 오른쪽 바깥에 찍으므로, 축 상한이 최댓값에 딱 맞으면 라벨이
    # 차트 밖으로 밀려 잘린다. 여유를 15% 고정으로 뒀더니 다시 잘렸다("11.76" 이
    # "11.7" 로 보였다) - 잘림은 값의 크기가 아니라 라벨의 글자 수에서 온다.
    # 최댓값 라벨이 4자(9.71)일 때 우연히 맞았을 뿐이다. 글자당 6% 로 잡는다.
    # 지연경고 분류기는 MAE 가 없고 회귀 모델은 경고 지표만 비어 있을 수 있다. 값이 없는
    # 행을 남기면 막대 없이 "NaN" 라벨만 찍힌다.
    data = data[data[field].notna()]
    hi = data[field].max()
    x_scale = alt.Undefined
    if pd.notna(hi) and hi > 0:
        chars = data[label_col].str.len().max() if label_col else len(format(hi, fmt))
        x_scale = alt.Scale(domain=[0, hi * (1 + 0.06 * chars)])

    data = data.assign(계열=data.model.map(series_of))
    chart = (
        alt.Chart(data)
        .mark_bar(cornerRadiusTopRight=4, cornerRadiusBottomRight=4)
        .encode(
            # 막대마다 값을 직접 찍으므로 세로 격자선은 정보를 더하지 않는다. 오히려 값
            # 라벨과 겹쳐("75%" 의 % 를 80% 선이 관통) 지저분해지므로 이 차트만 끈다.
            x=alt.X(
                f"{field}:Q",
                title=title,
                axis=alt.Axis(format=fmt, grid=False),
                scale=x_scale,
            ),
            # 2열로 좁아지면 기본 폭(180px)에서 "베이스라인(중앙값 -6분)" 이 잘린다.
            y=alt.Y("model:N", sort=sort, title=None, axis=alt.Axis(labelLimit=250)),
            color=alt.Color("계열:N", scale=series_scale(data.계열), legend=None),
            tooltip=[
                "model:N",
                alt.Tooltip("MAE:Q", format=".2f"),
                alt.Tooltip("RMSE:Q", format=".2f"),
                alt.Tooltip("R2:Q", format=".3f"),
                alt.Tooltip("적중률:Q", format=".0%"),
                alt.Tooltip("오경보율:Q", format=".0%"),
            ],
        )
    )
    # aqua 슬롯이 밝은 배경에서 대비 3:1 미만이라 값을 직접 표기한다.
    # color 를 mark 속성으로만 주면 막대에서 상속된 color 인코딩이 덮어써서 라벨이
    # 계열색으로 찍힌다(초록은 밝은 배경에서 2.82:1). 인코딩으로 덮어야 한다.
    text = alt.Text(f"{label_col}:N") if label_col else alt.Text(f"{field}:Q", format=fmt)
    labels = chart.mark_text(align="left", dx=6).encode(text=text, color=alt.value(LABEL))
    return base(alt.layer(chart, labels).properties(height=170))


st.title("✈️ 김해공항 항공편 ETA 예측")
st.caption("동아대학교 도전학기제 · 송하얼 · 박성준")

metar = load_metar(stamp(METAR_PATH))
dataset = load_dataset(stamp(DATASET_PATH))
metrics = load_metrics(stamp(METRICS_PATH))

if metar is None:
    st.warning(
        "전처리된 자료가 없습니다.\n\n"
        "```\npython src/collect_metar.py --start-year 2019\n"
        "python src/preprocess.py\n```"
    )
    st.stop()

tab_collect, tab_delay, tab_wx, tab_model, tab_predict = st.tabs(
    ["📥 수집 현황", "⏱ 지연 분석", "🌦 기상", "📊 모델 성능", "🔮 지연 예측"]
)

# ---------------------------------------------------------------- 수집 현황
with tab_collect:
    st.subheader("항공편 수집")
    days = load_collection_days(raw_stamp())

    if days.empty:
        st.info("아직 수집된 항공편이 없습니다. `python src/collect_flights.py`")
    else:
        lost = int((days.status == "복구 불가").sum())
        recoverable = int((days.status == "복구 가능").sum())

        c1, c2, c3, c4 = st.columns(4)
        c1.metric("수집일", f"{int((days.n > 0).sum())}일")
        c2.metric("총 항공편", f"{int(days.n.sum()):,}건")
        c3.metric("최근 수집", f"{days.loc[days.n > 0, 'date'].max()}")
        c4.metric("복구 불가", f"{lost}일", delta=None if lost == 0 else "영구 손실")

        if lost:
            st.error(
                f"**{lost}일이 영구 손실됐습니다.** API 는 D-{MAX_BACKFILL_DAYS} 까지만 "
                "조회를 허용해 되돌릴 수 없습니다."
            )
        if recoverable:
            st.warning(
                f"**{recoverable}일이 아직 복구 가능합니다.** 지금 "
                "`python src/collect_flights.py` 를 실행하세요."
            )
        if not lost and not recoverable:
            st.success("구멍 없이 연속 수집되고 있습니다.")

        st.altair_chart(
            base(
                alt.Chart(days)
                .mark_bar(cornerRadiusTopLeft=4, cornerRadiusTopRight=4, size=18)
                .encode(
                    x=alt.X("date:T", title=None),
                    y=alt.Y("n:Q", title="항공편 수"),
                    color=alt.Color(
                        "status:N",
                        title="상태",
                        scale=alt.Scale(
                            domain=["수집됨", "복구 가능", "복구 불가"],
                            range=[STATUS_GOOD, STATUS_WARNING, STATUS_CRITICAL],
                        ),
                    ),
                    tooltip=["date:T", "n:Q", "status:N"],
                )
                .properties(height=220)
            ),
            use_container_width=True,
        )

    st.subheader("기상 관측")
    c1, c2, c3 = st.columns(3)
    c1.metric("관측 건수", f"{len(metar):,}")
    c2.metric("시작", f"{metar['obs_time'].min():%Y-%m-%d}")
    c3.metric("최근", f"{metar['obs_time'].max():%Y-%m-%d}")

    stale = pd.Timestamp.now() - metar["obs_time"].max()
    if stale > timedelta(days=2):
        st.warning(
            f"기상 자료가 {stale.days}일 뒤처져 있습니다. 스케줄러는 항공편만 받습니다.\n\n"
            "```\npython src/collect_metar.py --start-year 2026\n```"
        )

# ---------------------------------------------------------------- 지연 분석
with tab_delay:
    if dataset is None:
        st.info("`python src/preprocess.py` 를 먼저 실행하세요.")
    else:
        st.subheader("도착지연 분포")
        st.caption(
            f"{len(dataset):,}편 · {dataset.sched_time.min():%Y-%m-%d} ~ "
            f"{dataset.sched_time.max():%Y-%m-%d} · 음수는 조기 도착"
        )

        c1, c2, c3, c4 = st.columns(4)
        c1.metric("중앙값", f"{dataset.delay_minutes.median():+.0f}분")
        c2.metric("평균", f"{dataset.delay_minutes.mean():+.1f}분")
        c3.metric("15분 초과 지연", f"{(dataset.delay_minutes > 15).mean() * 100:.1f}%")
        c4.metric("최대 지연", f"{dataset.delay_minutes.max():+.0f}분")

        st.altair_chart(
            base(
                alt.Chart(dataset)
                .mark_bar(cornerRadiusTopLeft=4, cornerRadiusTopRight=4)
                .encode(
                    x=alt.X("delay_minutes:Q", bin=alt.Bin(step=10), title="도착지연 (분)"),
                    y=alt.Y("count():Q", title="항공편 수"),
                    color=alt.Color(
                        "delay_minutes:Q",
                        bin=alt.Bin(step=10),
                        title="지연 (분)",
                        scale=alt.Scale(domain=[-60, 0, 60], range=DIVERGING, type="linear"),
                    ),
                    tooltip=[alt.Tooltip("count():Q", title="항공편")],
                )
                .properties(height=260)
            ),
            use_container_width=True,
        )

        st.subheader("구분별 지연")
        dim = st.selectbox(
            "기준",
            ["origin", "airline", "hour", "line"],
            format_func=lambda c: {
                "origin": "출발지",
                "airline": "항공사",
                "hour": "시간대",
                "line": "국내/국제",
            }[c],
        )
        agg = (
            dataset.groupby(dim)
            .agg(중앙값=("delay_minutes", "median"), 편수=("delay_minutes", "size"))
            .reset_index()
        )
        agg = agg[agg.편수 >= 3].sort_values("중앙값")

        st.altair_chart(
            base(
                alt.Chart(agg)
                .mark_bar(cornerRadiusTopRight=4, cornerRadiusBottomRight=4)
                .encode(
                    x=alt.X("중앙값:Q", title="지연 중앙값 (분)"),
                    y=alt.Y(f"{dim}:N", sort="x", title=None),
                    color=alt.Color(
                        "중앙값:Q",
                        title="지연 (분)",
                        scale=alt.Scale(domain=[-30, 0, 30], range=DIVERGING, type="linear"),
                    ),
                    tooltip=[f"{dim}:N", "중앙값:Q", "편수:Q"],
                )
                .properties(height=max(240, len(agg) * 22))
            ),
            use_container_width=True,
        )
        st.caption("표본 3편 미만은 제외했습니다.")

        if dataset.dep_delay.notna().any():
            st.subheader("출발지연 → 도착지연")
            sub = dataset[dataset.dep_delay.notna()]
            st.caption(
                f"국내선 {len(sub):,}편 (전체의 {len(sub) / len(dataset) * 100:.0f}%). "
                "계획에 약 25분의 여유가 있어 늦게 떠도 정시 도착하는 편이 많습니다."
            )
            st.altair_chart(
                base(
                    alt.Chart(sub)
                    .mark_circle(size=60, opacity=0.7, stroke="#fcfcfb", strokeWidth=2)
                    .encode(
                        x=alt.X("dep_delay:Q", title="출발지연 (분)"),
                        y=alt.Y("delay_minutes:Q", title="도착지연 (분)"),
                        color=alt.value(SERIES[0]),
                        tooltip=["flight_no:N", "origin:N", "dep_delay:Q", "delay_minutes:Q"],
                    )
                    .properties(height=300)
                ),
                use_container_width=True,
            )

# ---------------------------------------------------------------- 기상
with tab_wx:
    st.subheader("기상 추이")
    # precip_mm 은 넣지 않는다. RKPK 는 시간당 강수량을 보고하지 않아 항상 0 이다.
    label = {
        "visibility_km": "시정 (km)",
        "wind_ms": "풍속 (m/s)",
        "gust_ms": "돌풍 (m/s)",
        "temp_c": "기온 (°C)",
        "dewpoint_spread": "기온-이슬점 차 (°C)",
    }
    metric = st.selectbox("항목", list(label), format_func=label.get)
    recent = metar.tail(2000)

    st.altair_chart(
        base(
            alt.Chart(recent)
            .mark_line(strokeWidth=2, color=SERIES[0])
            .encode(
                x=alt.X("obs_time:T", title=None),
                y=alt.Y(f"{metric}:Q", title=label[metric]),
                tooltip=["obs_time:T", f"{metric}:Q"],
            )
            .properties(height=260)
        ),
        use_container_width=True,
    )

    st.subheader("악기상 발생률")
    st.caption(
        "과거 7년의 같은 달력 창(9/16~12/12, 88일)으로 본 결과 **눈·착빙은 확보할 수 "
        "없습니다** — 눈은 7년을 통틀어 1시간뿐입니다. 반면 비(18.3일)·안개와 박무(11.1일)·"
        "저시정(시정 8km 미만 20.7일)은 충분히 나옵니다. 다만 80%가 9월 하순~11월에 "
        "몰려 있어 12월 초는 거의 비어 있습니다. → `notebooks/03_climate_feasibility.ipynb`"
    )
    names = {
        "wx_ts": "뇌전",
        "wx_fg": "안개",
        "wx_sn": "눈",
        "wx_fz": "착빙",
        "wx_ra": "비",
        "wx_br": "박무",
    }
    monthly = (
        metar.groupby("month")[list(names)]
        .mean()
        .mul(100)
        .rename(columns=names)
        .reset_index()
        .melt("month", var_name="현상", value_name="발생률")
    )
    st.altair_chart(
        base(
            alt.Chart(monthly[monthly.현상.isin(["비", "박무"])])
            .mark_line(strokeWidth=2, point=alt.OverlayMarkDef(size=40))
            .encode(
                x=alt.X("month:O", title="월"),
                y=alt.Y("발생률:Q", title="발생률 (%)"),
                color=alt.Color("현상:N", scale=alt.Scale(range=SERIES[:2]), title=None),
                tooltip=["month:O", "현상:N", alt.Tooltip("발생률:Q", format=".2f")],
            )
            .properties(height=240)
        ),
        use_container_width=True,
    )
    st.dataframe(
        metar[list(names)].mean().mul(100).rename(names).round(2).rename("8년 발생률 (%)"),
        use_container_width=True,
    )

# ---------------------------------------------------------------- 모델 성능
with tab_model:
    if metrics is None or metrics.empty:
        st.info("`python src/train.py` 를 먼저 실행하세요.")
    else:
        st.subheader("모델 비교")
        subset = st.selectbox("표본", sorted(metrics.subset.unique()))
        latest = metrics[metrics.subset == subset]
        latest = latest[latest.run_at == latest.run_at.max()]

        st.caption(
            f"학습 {int(latest.n_train.iloc[0]):,}행 · 테스트 {int(latest.n_test.iloc[0]):,}행 · "
            f"{latest.run_at.iloc[0]}"
        )

        left, right = st.columns(2)
        with left:
            st.altair_chart(
                model_bar(latest, "MAE", "MAE (분) — 낮을수록 좋음", ".2f", "x"),
                use_container_width=True,
            )
        with right:
            if latest["적중률"].notna().any():
                n_delayed = int(latest["실제지연편수"].iloc[0])
                # 표본이 작아 8편 중 5편이 "63%" 로 보인다. 분수를 같이 찍어 분모를 드러낸다.
                # 퍼센트는 축·툴팁(d3) 과 맞추려고 반올림을 올림쪽으로 맞춘다 — 파이썬 기본
                # 서식은 0.625 를 62% 로 내려 같은 화면에서 두 값이 어긋난다.
                hits = latest.assign(
                    적중_라벨=[
                        f"{int(r * 100 + 0.5)}% ({n_delayed}편 중 {int(r * n_delayed + 0.5)}편)"
                        for r in latest["적중률"]
                    ]
                )
                st.altair_chart(
                    model_bar(
                        hits,
                        "적중률",
                        "15분 이상 지연 적중률 — 높을수록 좋음",
                        ".0%",
                        "-x",
                        label_col="적중_라벨",
                    ),
                    use_container_width=True,
                )
                st.caption(f"테스트셋의 15분 이상 지연 {n_delayed}편 중 경고한 비율입니다.")
            else:
                st.info("이 기록에는 적중률이 없습니다. `python src/train.py` 를 다시 실행하세요.")

        # 표본에 따라 순위가 뒤집힌다. 전체에서는 사전예측이 MAE 도 이기지만 국내선
        # 부분집합에서는 아직 베이스라인이 낮다. 문구를 고정하면 화면과 어긋나므로
        # 선택된 표본의 실제 수치를 보고 고른다.
        # 비교 대상은 메인인 사전예측이다. 이륙후는 출발지연을 쓰는 상한선 참고용이라
        # 최저 MAE 로 고르면 국내선 표본에서 이륙후(4.84)가 뽑혀 문구가 뒤집힌다.
        baseline = latest[latest.model.str.startswith("베이스라인")]
        pre = latest[latest.model.str.contains("사전예측")]
        base_mae = baseline.MAE.iloc[0] if len(baseline) else float("nan")
        pre_mae = pre.MAE.iloc[0] if len(pre) else float("nan")

        if not (pre_mae < base_mae):
            st.info(
                f"**이 표본에서는 MAE 순위를 믿지 마세요.** 지연이 0 근처에 몰려 있어 "
                f"상수 예측인 베이스라인이 MAE {base_mae:.2f}분으로 사전예측({pre_mae:.2f}분)보다 "
                f"낮지만, 정작 예측이 "
                f"필요한 15분 이상 지연은 구조적으로 한 건도 잡지 못해 적중률이 0% 입니다. "
                f"적중률만 봐도 안 됩니다 — 막대에 커서를 올리면 오경보율이 같이 나옵니다."
            )
        else:
            st.info(
                f"**사전예측이 MAE {pre_mae:.2f}분으로 베이스라인"
                f"({base_mae:.2f}분)을 앞섭니다.** 베이스라인은 상수 예측이라 MAE 를 낮게 "
                f"받으면서도 15분 이상 지연은 한 건도 잡지 못해 적중률이 0% 입니다 — "
                f"두 지표를 함께 봐야 하는 이유입니다. "
                f"적중률만 봐도 안 됩니다 — 막대에 커서를 올리면 오경보율이 같이 나옵니다."
            )

        st.warning(
            "표본이 다르면 MAE 를 직접 빼지 마세요. 사전 예측은 전체, 이륙 후는 국내선에서만 "
            "학습됩니다. `python src/train.py --dep-delay-only` 로 같은 표본에서 비교하세요."
        )

        st.subheader("성능 추이")
        st.caption("표본이 늘면서 베이스라인 대비 개선폭이 커지는지가 핵심입니다.")
        # 같은 표본 크기로 여러 번 돌린 기록이 있다(n_train=123 에 5회). 그대로 그리면
        # 한 x 에 점이 여러 개 찍혀 선이 수직으로 꺾이고, 같은 표본에서의 실행 편차가
        # 표본이 늘어 생긴 변화처럼 읽힌다. 표본 크기별로 최신 실행만 남긴다.
        # (전체 기록은 아래 expander 에 그대로 있다.)
        trend = (
            metrics[metrics.subset == subset]
            .sort_values("run_at")
            .drop_duplicates(subset=["model", "n_train"], keep="last")
            .assign(계열=lambda f: f.model.map(series_of))
        )
        st.altair_chart(
            base(
                alt.Chart(trend)
                .mark_line(strokeWidth=2, point=alt.OverlayMarkDef(size=50))
                .encode(
                    x=alt.X("n_train:Q", title="학습 표본 수"),
                    y=alt.Y("MAE:Q", title="MAE (분)"),
                    color=alt.Color("계열:N", scale=series_scale(trend.계열), title=None),
                    tooltip=["model:N", "n_train:Q", alt.Tooltip("MAE:Q", format=".2f")],
                )
                .properties(height=260)
            ),
            use_container_width=True,
        )

        with st.expander("전체 기록"):
            st.dataframe(metrics.sort_values("run_at", ascending=False), use_container_width=True)

# ---------------------------------------------------------------- 지연 예측
with tab_predict:
    if dataset is None:
        st.info("`python src/preprocess.py` 를 먼저 실행하세요.")
    else:
        st.subheader("도착지연 예측")
        st.caption(
            "출발 전에 알 수 있는 정보(기상·노선·시간대)만 쓰는 사전예측 모델입니다. "
            "기상은 고른 시각에 **실제로 관측된** 김해 METAR 를 그대로 넣습니다."
        )
        model, cats, median, test_start = load_predictor(stamp(DATASET_PATH))

        latest_obs = metar.obs_time.max()
        c1, c2, c3, c4 = st.columns(4)
        day = c1.date_input(
            "운항일",
            value=PREDICT_DEFAULT_DAY,
            min_value=dataset.sched_time.min().date(),
            max_value=latest_obs.date(),
        )
        hour = c2.selectbox(
            "계획 도착 시각", range(24), index=PREDICT_DEFAULT_HOUR, format_func="{:02d}시".format
        )
        origin = c3.selectbox("출발지", dataset.origin.value_counts().index)
        on_route = dataset[dataset.origin == origin]
        airline = c4.selectbox("항공사", on_route.airline.value_counts().index)

        hour_key = pd.Timestamp(day) + pd.Timedelta(hours=hour)
        wx = metar[metar.hour_key == hour_key]

        if wx.empty:
            st.warning(f"{hour_key:%Y-%m-%d %H}시 METAR 가 없습니다. 아카이브의 산발적 결측입니다.")
        else:
            row = wx.iloc[0].copy()
            # 노선마다 국내/국제는 하나로 정해져 있다.
            row["origin"], row["airline"], row["line"] = origin, airline, on_route.line.iloc[0]
            row["hour"], row["dow"], row["month"] = hour, hour_key.dayofweek, hour_key.month
            # 출발지 기상(o_*)·편명 이력(fn_*)은 dataset 에 있는 같은 노선·시각 편의 값을 쓴다.
            # 그 시각에 실제 운항한 편이 없으면 NaN 이다(모델은 결측을 그대로 처리한다).
            same = dataset[(dataset.origin == origin) & (dataset.hour_key == hour_key)]
            for col in [*ORIGIN_WX, *FLIGHT_HIST]:
                row[col] = same[col].iloc[0] if len(same) else float("nan")
            x = pd.DataFrame([row[FEATURES_PRE]]).astype(dict.fromkeys(FEATURES_PRE, float) | cats)
            pred = float(model.predict(x)[0])

            c1, c2, c3 = st.columns(3)
            c1.metric("사전예측 도착지연", f"{pred:+.0f}분")
            c2.metric("베이스라인 (학습셋 중앙값)", f"{median:+.0f}분")
            c3.metric(
                f"{DELAY_THRESHOLD}분 이상 지연 경고",
                "경고" if pred >= DELAY_THRESHOLD else "없음",
            )

            flags = [
                n
                for c, n in {
                    "wx_ra": "비",
                    "wx_br": "박무",
                    "wx_fg": "안개",
                    "wx_ts": "뇌전",
                }.items()
                if row[c]
            ]
            st.caption(
                f"사용한 기상 ({hour_key:%m-%d %H}시 관측): 시정 {row.visibility_km:.1f}km · "
                f"풍속 {row.wind_ms:.1f}m/s · 돌풍 "
                f"{'없음' if pd.isna(row.gust_ms) else f'{row.gust_ms:.1f}m/s'} · "
                f"횡풍 {row.crosswind_ms:.1f}m/s · 현상 {', '.join(flags) or '없음'}"
            )

            if hour_key < test_start:
                st.warning(
                    f"**학습에 쓰인 기간입니다.** 모델은 {test_start:%m-%d %H:%M} 이전 편을 보고 "
                    "학습했으므로 이 시각의 실제값과 가깝게 나와도 성능이 아닙니다. "
                    f"시연은 {test_start:%m-%d} 이후 날짜로 하세요."
                )

            actual = dataset[(dataset.hour_key == hour_key) & (dataset.origin == origin)]
            if actual.empty:
                st.info(
                    "이 시각·출발지에 실제 도착 기록이 없습니다 (수집 전이거나 운항이 없는 시각)."
                )
            else:
                st.markdown("**같은 시각·출발지의 실제 도착편**")
                # 예측은 고른 항공사 한 편에 대한 값인데 표에는 다른 항공사도 섞인다.
                # 예측 대상을 맨 위로 올리고 표시해 어느 행과 비교할지 드러낸다.
                mine = actual.airline == airline
                # 날짜는 위에서 이미 골랐으므로 시각만 찍는다. 자정을 넘겨 도착하면 +1 을 붙인다.
                next_day = actual.actual_time.dt.date > actual.sched_time.dt.date
                table = pd.DataFrame(
                    {
                        "": mine.map({True: "▶ 예측 대상", False: ""}),
                        "편명": actual.flight_no,
                        "항공사": actual.airline,
                        "계획": actual.sched_time.dt.strftime("%H:%M"),
                        "실제": actual.actual_time.dt.strftime("%H:%M")
                        + next_day.map({True: " (+1)", False: ""}),
                        "실제 지연(분)": actual.delay_minutes,
                    }
                ).sort_values("", ascending=False, kind="stable")
                st.dataframe(table, hide_index=True, use_container_width=True)
                if not mine.any():
                    st.caption(
                        f"이 시각에 {airline} 편은 없었습니다. 다른 항공사 편만 참고로 보여줍니다."
                    )

        # 화면의 숫자 하나가 확정 예보처럼 읽히지 않도록, 이 모델이 얼마나 틀리는지 붙인다.
        if metrics is not None:
            pre = metrics[(metrics.subset == "전체") & metrics.model.str.contains("사전예측")]
            if len(pre):
                last = pre.iloc[-1]
                st.info(
                    f"이 모델은 테스트셋 {int(last.n_test):,}편에서 평균 **{last.MAE:.1f}분** 틀렸고, "
                    f"{DELAY_THRESHOLD}분 이상 지연편 {int(last.실제지연편수)}편 중 "
                    f"**{last.적중률:.0%}** 만 미리 경고했습니다. 참고값으로 보세요."
                )

        # ------------------------------------------------ 실제 편으로 단계별 시연
        st.divider()
        st.subheader("실제 운항편 단계별 예측")
        st.caption(
            "실제로 운항한 편을 골라, 정보가 늘어날 때마다 예측이 어떻게 바뀌는지 봅니다. "
            "모델은 **운항일 전날까지의 자료로만** 학습하므로 그날 실적은 보지 않습니다."
        )
        days = sorted(dataset.sched_time.dt.date.unique())
        c1, c2 = st.columns([1, 2])
        demo_day = c1.date_input(
            "운항일 ",
            value=DEMO_DAY if DEMO_DAY in days else days[-1],
            min_value=days[1],  # 첫날은 학습 자료가 없다
            max_value=days[-1],
        )
        flights = dataset[dataset.sched_time.dt.date == demo_day].sort_values("sched_time")
        if flights.empty:
            st.info("이 날짜에 수집된 도착편이 없습니다.")
        else:
            labels = (
                flights.flight_no
                + " · "
                + flights.origin
                + "→PUS · "
                + flights.sched_time.dt.strftime("%H:%M")
            ).tolist()
            default = next((i for i, f in enumerate(flights.flight_no) if f == DEMO_FLIGHT), 0)
            pick = c2.selectbox(
                "도착편", range(len(labels)), index=default, format_func=labels.__getitem__
            )
            f = flights.iloc[[pick]]
            m = load_stage_models(stamp(DATASET_PATH), demo_day)

            def predict(name: str, feats: list[str]) -> float:
                model, cats = m[name]
                return float(model.predict(f[feats].astype(cats))[0])

            stages = [("베이스라인", m["median"], "학습셋 중앙값")]
            stages.append(("사전예측", predict("사전예측", FEATURES_PRE), "출발 전"))
            rot = f.rot_delay.iloc[0]
            stages.append(
                (
                    "회전편후",
                    predict("회전편후", FEATURES_ROT),
                    "짝편 정보 없음" if pd.isna(rot) else f"짝편 출발지연 {rot:+.0f}분",
                )
            )
            dep = f.dep_delay.iloc[0]
            if pd.notna(dep):
                stages.append(
                    (
                        "이륙후",
                        predict("이륙후", [*FEATURES_ROT, "dep_delay"]),
                        f"출발지연 {dep:+.0f}분",
                    )
                )

            actual_delay = f.delay_minutes.iloc[0]
            cols = st.columns(len(stages) + 1)
            for col, (name, value, note) in zip(cols[:-1], stages, strict=True):
                col.metric(
                    name,
                    f"{value:+.0f}분",
                    f"오차 {abs(value - actual_delay):.0f}분",
                    delta_color="off",
                    help=note,
                )
                col.caption(note)
            cols[-1].metric("실제", f"{actual_delay:+.0f}분")
            cols[-1].caption(
                f"{f.sched_time.iloc[0]:%H:%M} 계획 → {f.actual_time.iloc[0]:%H:%M} 도착"
            )

            # 숫자 하나가 확정 예보처럼 읽히지 않도록 회전편후 정보로 낸 범위를 붙인다.
            pct = round((INTERVAL[1] - INTERVAL[0]) * 100)
            if m["구간"] is None:
                st.caption(f"{pct}% 예측 구간은 학습 자료가 2주 넘게 쌓인 날부터 냅니다.")
            else:
                model, cats, margin = m["구간"]
                lo, hi = sorted(model.predict(f[FEATURES_ROT].astype(cats))[0])
                lo, hi = lo - margin, hi + margin
                inside = lo <= actual_delay <= hi
                st.markdown(
                    f"**{pct}% 예측 구간 {lo:+.0f} ~ {hi:+.0f}분** (회전편후 정보) · 실제 "
                    f"{actual_delay:+.0f}분은 구간 " + ("안" if inside else "밖")
                )
                st.caption(
                    f"실제 지연이 10편 중 {pct // 10}편꼴로 이 범위에 들도록, 학습 자료의 마지막 1주로 "
                    "폭을 보정했습니다(CQR). 한 편이 구간 밖이라고 모델이 틀린 것은 아닙니다."
                )

            clf, cats = m["경고"]
            prob = float(clf.predict_proba(f[FEATURES_ROT].astype(cats))[0, 1])
            warned = prob >= WARN_PROB
            st.markdown(
                f"**{DELAY_THRESHOLD}분 이상 지연 확률 {prob:.0%}** → "
                + ("⚠️ 경고" if warned else "경고 없음")
                + f" (기준 {WARN_PROB:.0%}) · 실제 "
                + ("지연" if actual_delay >= DELAY_THRESHOLD else "지연 아님")
            )
            if pd.isna(dep):
                st.caption(
                    "이륙후 단계는 김포·제주 출발 국내선에만 있습니다(출발지연 자료가 국내선뿐)."
                )
