"use client";

import React, { useEffect, useRef, useState, useMemo, useCallback } from "react";
import {
  AutoscaleInfo,
  createChart,
  ColorType,
  CrosshairMode,
  IChartApi,
  IPriceLine,
  ISeriesApi,
  LineStyle,
  LogicalRange,
  SeriesMarker,
  Time,
} from "lightweight-charts";
import { Maximize2 } from "lucide-react";
import {
  Candle,
  ClosedTrade,
  Order,
  Position,
  StockProfile,
  Tick,
  TimeframeCode,
} from "@/types/telemetry";

interface InteractiveChartPanelProps {
  symbol: string;
  profile?: StockProfile;
  candles: Candle[];
  tick?: Tick;
  orders: Order[];
  positions?: Position[];
  closedTrades?: ClosedTrade[];
  timeframe?: TimeframeCode;
  onTimeframeChange?: (tf: TimeframeCode) => void;
}

interface ChartBarPoint {
  time: Time;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
  vwap: number;
  ema_200: number;
}

interface MacdPoint {
  time: Time;
  macd: number;
  signal: number;
  histogram: number;
}

const TIMEFRAME_BUTTONS: { label: string; value: TimeframeCode }[] = [
  { label: "1m", value: "M1" },
  { label: "3m", value: "M3" },
  { label: "5m", value: "M5" },
  { label: "15m", value: "M15" },
];

const istDateTimeFormatter = new Intl.DateTimeFormat("en-IN", {
  timeZone: "Asia/Kolkata",
  month: "short",
  day: "2-digit",
  hour: "2-digit",
  minute: "2-digit",
  hour12: false,
});

const istTimeOnlyFormatter = new Intl.DateTimeFormat("en-IN", {
  timeZone: "Asia/Kolkata",
  hour: "2-digit",
  minute: "2-digit",
  hour12: false,
});

function formatTimeSecToIST(time: Time, includeDate: boolean): string {
  if (typeof time === "number") {
    const dt = new Date(time * 1000);
    return includeDate ? istDateTimeFormatter.format(dt) : istTimeOnlyFormatter.format(dt);
  }
  return String(time);
}

function computeMacdSeries(bars: ChartBarPoint[], fast = 12, slow = 26, signalPeriod = 9): MacdPoint[] {
  if (bars.length === 0) return [];
  const aFast = 2 / (fast + 1);
  const aSlow = 2 / (slow + 1);
  const aSig = 2 / (signalPeriod + 1);

  let emaFast = bars[0].close;
  let emaSlow = bars[0].close;
  let sigLine = 0;

  return bars.map((bar, idx) => {
    if (idx > 0) {
      emaFast = bar.close * aFast + emaFast * (1 - aFast);
      emaSlow = bar.close * aSlow + emaSlow * (1 - aSlow);
    }
    const macd = emaFast - emaSlow;
    sigLine = idx === 0 ? macd : macd * aSig + sigLine * (1 - aSig);
    return {
      time: bar.time,
      macd: Math.round(macd * 1000) / 1000,
      signal: Math.round(sigLine * 1000) / 1000,
      histogram: Math.round((macd - sigLine) * 1000) / 1000,
    };
  });
}

function computeDailyCpr(bars: ChartBarPoint[]): { pivot: number; tc: number; bc: number } | null {
  if (bars.length < 2) return null;
  const byDate = new Map<string, ChartBarPoint[]>();
  for (const bar of bars) {
    const dateKey = new Date(Number(bar.time) * 1000).toLocaleDateString("en-CA", {
      timeZone: "Asia/Kolkata",
    });
    const group = byDate.get(dateKey) || [];
    group.push(bar);
    byDate.set(dateKey, group);
  }

  const dates = Array.from(byDate.keys()).sort();
  if (dates.length < 2) return null;

  // Compute Central Pivot Range from previous completed session's H / L / C
  const prevBars = byDate.get(dates[dates.length - 2]) || [];
  if (prevBars.length === 0) return null;

  const prevHigh = Math.max(...prevBars.map((b) => b.high));
  const prevLow = Math.min(...prevBars.map((b) => b.low));
  const prevClose = prevBars[prevBars.length - 1].close;

  const pivot = (prevHigh + prevLow + prevClose) / 3;
  const bcRaw = (prevHigh + prevLow) / 2;
  const tcRaw = 2 * pivot - bcRaw;
  return {
    pivot: Math.round(pivot * 100) / 100,
    tc: Math.round(Math.max(tcRaw, bcRaw) * 100) / 100,
    bc: Math.round(Math.min(tcRaw, bcRaw) * 100) / 100,
  };
}

export const InteractiveChartPanel: React.FC<InteractiveChartPanelProps> = ({
  symbol,
  profile,
  candles,
  tick,
  orders,
  positions = [],
  closedTrades = [],
  timeframe = "M5",
  onTimeframeChange,
}) => {
  const chartContainerRef = useRef<HTMLDivElement>(null);
  const macdContainerRef = useRef<HTMLDivElement>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const macdChartRef = useRef<IChartApi | null>(null);

  const candleSeriesRef = useRef<ISeriesApi<"Candlestick"> | null>(null);
  const vwapSeriesRef = useRef<ISeriesApi<"Line"> | null>(null);
  const ema200SeriesRef = useRef<ISeriesApi<"Line"> | null>(null);
  const volumeSeriesRef = useRef<ISeriesApi<"Histogram"> | null>(null);

  const macdHistSeriesRef = useRef<ISeriesApi<"Histogram"> | null>(null);
  const macdLineSeriesRef = useRef<ISeriesApi<"Line"> | null>(null);
  const macdSignalSeriesRef = useRef<ISeriesApi<"Line"> | null>(null);

  const priceLinesRef = useRef<IPriceLine[]>([]);
  const cprLinesRef = useRef<IPriceLine[]>([]);

  // User manual pan/zoom interaction flag & bidirectional range lock
  const userManuallyZoomedRef = useRef<boolean>(false);
  const syncingRangeRef = useRef<boolean>(false);

  const [showVwap, setShowVwap] = useState(true);
  const [showEma200, setShowEma200] = useState(true);
  const [showCpr, setShowCpr] = useState(true);
  const [showMacd, setShowMacd] = useState(true);
  const [showVolume, setShowVolume] = useState(true);

  const showCprRef = useRef<boolean>(true);
  const cprLevelsRef = useRef<{ pivot: number; tc: number; bc: number } | null>(null);

  // Sort and deduplicate candles by epoch timestamp for Lightweight Charts
  const chartData: ChartBarPoint[] = useMemo(() => {
    if (candles && candles.length > 0) {
      const sorted = candles
        .slice()
        .sort(
          (a, b) =>
            new Date(a.timestamp_ist).getTime() -
            new Date(b.timestamp_ist).getTime()
        );
      const dedupMap = new Map<number, (typeof sorted)[0]>();
      for (const c of sorted) {
        const timeSec = Math.floor(new Date(c.timestamp_ist).getTime() / 1000);
        if (!Number.isNaN(timeSec) && timeSec > 0) {
          dedupMap.set(timeSec, c);
        }
      }
      return Array.from(dedupMap.entries()).map(([timeSec, c]) => ({
        time: timeSec as Time,
        open: c.open,
        high: c.high,
        low: c.low,
        close: c.close,
        volume: c.volume,
        vwap: c.vwap,
        ema_200: c.ema_200,
      }));
    }

    const basePrice = tick?.ltp || 2500;
    const nowSec = Math.floor(Date.now() / 1000);
    return [
      {
        time: (nowSec - 300) as Time,
        open: basePrice * 0.998,
        high: basePrice * 1.002,
        low: basePrice * 0.997,
        close: basePrice * 0.999,
        volume: 25000,
        vwap: basePrice * 0.999,
        ema_200: basePrice * 0.995,
      },
      {
        time: nowSec as Time,
        open: basePrice * 0.999,
        high: basePrice * 1.004,
        low: basePrice * 0.998,
        close: basePrice,
        volume: 45000,
        vwap: basePrice * 1.001,
        ema_200: basePrice * 0.995,
      },
    ];
  }, [candles, tick]);

  const cprLevels = useMemo(() => {
    for (let i = candles.length - 1; i >= 0; i -= 1) {
      const srvCpr = candles[i]?.cpr;
      if (srvCpr && srvCpr.pivot > 0 && srvCpr.tc > 0 && srvCpr.bc > 0) {
        return {
          pivot: Math.round(srvCpr.pivot * 100) / 100,
          tc: Math.round(Math.max(srvCpr.tc, srvCpr.bc) * 100) / 100,
          bc: Math.round(Math.min(srvCpr.tc, srvCpr.bc) * 100) / 100,
        };
      }
    }
    return computeDailyCpr(chartData);
  }, [candles, chartData]);

  showCprRef.current = showCpr;
  cprLevelsRef.current = cprLevels;

  const macdData = useMemo(() => computeMacdSeries(chartData), [chartData]);

  // Snap marker epochs to the closest available candle timestamp so markers always render cleanly
  const snapToCandleTime = useCallback(
    (isoTs: string): Time | null => {
      if (chartData.length === 0) return null;
      const targetSec = Math.floor(new Date(isoTs).getTime() / 1000);
      if (Number.isNaN(targetSec)) return null;

      let closest = Number(chartData[0].time);
      let minDiff = Math.abs(targetSec - closest);
      for (const bar of chartData) {
        const bSec = Number(bar.time);
        const diff = Math.abs(targetSec - bSec);
        if (diff < minDiff) {
          minDiff = diff;
          closest = bSec;
        }
      }
      return closest as Time;
    },
    [chartData]
  );

  // Order fill & closed-trade exit markers on chart
  const markers = useMemo(() => {
    const mList: SeriesMarker<Time>[] = [];
    const symbolClosed = closedTrades.filter((t) => t.symbol === symbol);
    const closedOrderIds = new Set(symbolClosed.map((t) => t.order_id));

    for (const ct of symbolClosed) {
      const entrySnapped = snapToCandleTime(ct.entry_time);
      if (entrySnapped !== null) {
        mList.push({
          time: entrySnapped,
          position: ct.side === "BUY" ? "belowBar" : "aboveBar",
          color: ct.side === "BUY" ? "#10B981" : "#F43F5E",
          shape: ct.side === "BUY" ? "arrowUp" : "arrowDown",
          text: `${ct.side === "BUY" ? "▲" : "▼"} ${ct.side} @₹${ct.entry_price.toFixed(1)}`,
        });
      }
      const exitSnapped = snapToCandleTime(ct.exit_time);
      if (exitSnapped !== null) {
        const isSl = ct.exit_reason === "SL_HIT";
        const isTarget = ct.exit_reason === "TARGET_HIT";
        mList.push({
          time: exitSnapped,
          position: ct.side === "BUY" ? "aboveBar" : "belowBar",
          color: isSl ? "#F43F5E" : isTarget ? "#10B981" : "#F59E0B",
          shape: isSl ? "circle" : "arrowDown",
          text: isSl
            ? `✖ SL HIT @₹${ct.actual_exit_price.toFixed(1)}`
            : isTarget
            ? `▼ TARGET HIT @₹${ct.actual_exit_price.toFixed(1)}`
            : `■ ${ct.exit_reason} @₹${ct.actual_exit_price.toFixed(1)}`,
        });
      }
    }

    const symbolOrders = orders.filter(
      (o) => o.tradingsymbol === symbol && o.status === "FILLED" && !closedOrderIds.has(o.order_id)
    );
    for (const ord of symbolOrders) {
      const ordSnapped = snapToCandleTime(ord.created_at_ist);
      if (ordSnapped === null) continue;
      const isBuy = ord.side === "BUY";
      const fillPx = ord.average_fill_price || ord.limit_price || 0;
      mList.push({
        time: ordSnapped,
        position: isBuy ? "belowBar" : "aboveBar",
        color: isBuy ? "#10B981" : "#F43F5E",
        shape: isBuy ? "arrowUp" : "arrowDown",
        text: `${isBuy ? "▲" : "▼"} ${ord.exit_reason || ord.side} @₹${fillPx.toFixed(1)}`,
      });
    }

    return mList.sort((a, b) => Number(a.time) - Number(b.time));
  }, [orders, closedTrades, symbol, snapToCandleTime]);

  // Active position or most recent closed trade levels for ENTRY / TARGET / SL dashed price lines
  const activeLevels = useMemo(() => {
    const activePos = positions.find((p) => p.tradingsymbol === symbol && p.quantity > 0);
    if (activePos) {
      return {
        entry: activePos.average_entry_price,
        sl: activePos.stop_loss,
        target: activePos.target_price,
      };
    }
    const symbolClosed = closedTrades.filter((t) => t.symbol === symbol);
    if (symbolClosed.length > 0) {
      const latest = symbolClosed[symbolClosed.length - 1];
      return {
        entry: latest.entry_price,
        sl: latest.sl_price,
        target: latest.target_price,
      };
    }
    return null;
  }, [positions, closedTrades, symbol]);

  // Auto-Frame Recent Candles
  const autoFrameRecentCandles = useCallback(() => {
    if (!chartRef.current || chartData.length === 0) return;
    const chart = chartRef.current;

    chart.priceScale("right").applyOptions({
      autoScale: true,
      scaleMargins: { top: 0.12, bottom: 0.18 },
    });

    const totalBars = chartData.length;
    if (totalBars <= 90) {
      chart.timeScale().fitContent();
      macdChartRef.current?.timeScale().fitContent();
    } else {
      const range = {
        from: Math.max(0, totalBars - 75),
        to: totalBars + 3,
      };
      chart.timeScale().setVisibleLogicalRange(range);
      macdChartRef.current?.timeScale().setVisibleLogicalRange(range);
    }
  }, [chartData.length]);

  // Initialize Main Candlestick Chart
  useEffect(() => {
    if (!chartContainerRef.current) return;

    const chart = createChart(chartContainerRef.current, {
      layout: {
        background: { type: ColorType.Solid, color: "#090D16" },
        textColor: "#94A3B8",
        fontSize: 11,
        fontFamily: "JetBrains Mono, monospace",
      },
      localization: {
        locale: "en-IN",
        timeFormatter: (time: Time) => formatTimeSecToIST(time, true),
      },
      grid: {
        vertLines: { color: "#1F2B44" },
        horzLines: { color: "#1F2B44" },
      },
      crosshair: {
        mode: CrosshairMode.Normal,
        vertLine: { color: "#38BDF8", width: 1, style: 2 },
        horzLine: { color: "#38BDF8", width: 1, style: 2 },
      },
      rightPriceScale: {
        borderColor: "#1F2B44",
        autoScale: true,
        scaleMargins: { top: 0.12, bottom: 0.18 },
      },
      timeScale: {
        borderColor: "#1F2B44",
        timeVisible: true,
        secondsVisible: false,
        rightOffset: 5,
        tickMarkFormatter: (time: Time) => formatTimeSecToIST(time, false),
      },
    });

    const candleSeries = chart.addCandlestickSeries({
      upColor: "#10B981",
      downColor: "#F43F5E",
      borderVisible: false,
      wickUpColor: "#10B981",
      wickDownColor: "#F43F5E",
      autoscaleInfoProvider: (original: () => AutoscaleInfo | null) => {
        const res = original();
        if (!res || !res.priceRange) return res;
        const cpr = cprLevelsRef.current;
        if (!showCprRef.current || !cpr) return res;
        const cprVals = [cpr.tc, cpr.pivot, cpr.bc].filter((v) => Number.isFinite(v) && v > 0);
        if (cprVals.length === 0) return res;
        return {
          ...res,
          priceRange: {
            minValue: Math.min(res.priceRange.minValue, ...cprVals),
            maxValue: Math.max(res.priceRange.maxValue, ...cprVals),
          },
        };
      },
    });

    const volumeSeries = chart.addHistogramSeries({
      color: "#38BDF8",
      priceFormat: { type: "volume" },
      priceScaleId: "",
    });
    volumeSeries.priceScale().applyOptions({
      scaleMargins: { top: 0.8, bottom: 0 },
    });

    const vwapSeries = chart.addLineSeries({
      color: "#06B6D4",
      lineWidth: 2,
      title: "VWAP",
      priceLineVisible: false,
    });

    const ema200Series = chart.addLineSeries({
      color: "#F59E0B",
      lineWidth: 1,
      title: "EMA(200)",
      priceLineVisible: false,
    });

    chartRef.current = chart;
    candleSeriesRef.current = candleSeries;
    volumeSeriesRef.current = volumeSeries;
    vwapSeriesRef.current = vwapSeries;
    ema200SeriesRef.current = ema200Series;

    const handleMainRangeChange = (range: LogicalRange | null) => {
      if (!range || syncingRangeRef.current || !macdChartRef.current) return;
      syncingRangeRef.current = true;
      try {
        macdChartRef.current.timeScale().setVisibleLogicalRange(range);
      } finally {
        syncingRangeRef.current = false;
      }
    };
    chart.timeScale().subscribeVisibleLogicalRangeChange(handleMainRangeChange);

    const container = chartContainerRef.current;
    const handleUserInteraction = () => {
      userManuallyZoomedRef.current = true;
    };
    container.addEventListener("wheel", handleUserInteraction, { passive: true });
    container.addEventListener("pointerdown", handleUserInteraction, { passive: true });
    container.addEventListener("touchstart", handleUserInteraction, { passive: true });

    const handleResize = () => {
      if (chartContainerRef.current) {
        chart.applyOptions({
          width: chartContainerRef.current.clientWidth,
          height: chartContainerRef.current.clientHeight,
        });
      }
    };

    const resizeObserver = new ResizeObserver(() => handleResize());
    resizeObserver.observe(container);
    window.addEventListener("resize", handleResize);
    handleResize();

    return () => {
      chart.timeScale().unsubscribeVisibleLogicalRangeChange(handleMainRangeChange);
      resizeObserver.disconnect();
      container.removeEventListener("wheel", handleUserInteraction);
      container.removeEventListener("pointerdown", handleUserInteraction);
      container.removeEventListener("touchstart", handleUserInteraction);
      window.removeEventListener("resize", handleResize);
      priceLinesRef.current = [];
      cprLinesRef.current = [];
      chart.remove();
      chartRef.current = null;
    };
  }, []);

  // Initialize & Sync MACD (12, 26, 9) Sub-Pane Chart
  useEffect(() => {
    if (!showMacd || !macdContainerRef.current) {
      macdChartRef.current = null;
      macdHistSeriesRef.current = null;
      macdLineSeriesRef.current = null;
      macdSignalSeriesRef.current = null;
      return;
    }

    const macdChart = createChart(macdContainerRef.current, {
      layout: {
        background: { type: ColorType.Solid, color: "#090D16" },
        textColor: "#94A3B8",
        fontSize: 10,
        fontFamily: "JetBrains Mono, monospace",
      },
      localization: {
        locale: "en-IN",
        timeFormatter: (time: Time) => formatTimeSecToIST(time, true),
      },
      grid: {
        vertLines: { color: "#1F2B44" },
        horzLines: { color: "#1F2B44" },
      },
      crosshair: {
        mode: CrosshairMode.Normal,
        vertLine: { color: "#38BDF8", width: 1, style: 2 },
        horzLine: { color: "#38BDF8", width: 1, style: 2 },
      },
      rightPriceScale: {
        borderColor: "#1F2B44",
        autoScale: true,
        scaleMargins: { top: 0.12, bottom: 0.12 },
      },
      timeScale: {
        borderColor: "#1F2B44",
        timeVisible: true,
        secondsVisible: false,
        rightOffset: 5,
        tickMarkFormatter: (time: Time) => formatTimeSecToIST(time, false),
      },
    });

    const histSeries = macdChart.addHistogramSeries({
      priceFormat: { type: "price", precision: 2, minMove: 0.01 },
      priceLineVisible: false,
    });
    const macdLine = macdChart.addLineSeries({
      color: "#38BDF8",
      lineWidth: 2,
      title: "MACD",
      priceLineVisible: false,
    });
    const signalLine = macdChart.addLineSeries({
      color: "#F59E0B",
      lineWidth: 1,
      title: "Signal",
      priceLineVisible: false,
    });

    macdChartRef.current = macdChart;
    macdHistSeriesRef.current = histSeries;
    macdLineSeriesRef.current = macdLine;
    macdSignalSeriesRef.current = signalLine;

    const handleMacdRangeChange = (range: LogicalRange | null) => {
      if (!range || syncingRangeRef.current || !chartRef.current) return;
      syncingRangeRef.current = true;
      try {
        chartRef.current.timeScale().setVisibleLogicalRange(range);
      } finally {
        syncingRangeRef.current = false;
      }
    };
    macdChart.timeScale().subscribeVisibleLogicalRangeChange(handleMacdRangeChange);

    const container = macdContainerRef.current;
    const handleResize = () => {
      if (macdContainerRef.current) {
        macdChart.applyOptions({
          width: macdContainerRef.current.clientWidth,
          height: macdContainerRef.current.clientHeight,
        });
      }
    };
    const resizeObserver = new ResizeObserver(() => handleResize());
    resizeObserver.observe(container);
    window.addEventListener("resize", handleResize);
    handleResize();

    return () => {
      macdChart.timeScale().unsubscribeVisibleLogicalRangeChange(handleMacdRangeChange);
      resizeObserver.disconnect();
      window.removeEventListener("resize", handleResize);
      macdChart.remove();
      macdChartRef.current = null;
      macdHistSeriesRef.current = null;
      macdLineSeriesRef.current = null;
      macdSignalSeriesRef.current = null;
    };
  }, [showMacd]);

  // Update main chart series & synchronized MACD series data
  useEffect(() => {
    if (!candleSeriesRef.current || chartData.length === 0) return;

    candleSeriesRef.current.setData(
      chartData.map((d) => ({
        time: d.time,
        open: d.open,
        high: d.high,
        low: d.low,
        close: d.close,
      }))
    );

    if (volumeSeriesRef.current) {
      volumeSeriesRef.current.setData(
        showVolume
          ? chartData.map((d) => ({
              time: d.time,
              value: d.volume,
              color: d.close >= d.open ? "rgba(16, 185, 129, 0.4)" : "rgba(244, 63, 94, 0.4)",
            }))
          : []
      );
    }

    if (vwapSeriesRef.current) {
      vwapSeriesRef.current.setData(
        showVwap
          ? chartData
              .filter((d) => d.vwap != null && d.vwap > 0)
              .map((d) => ({ time: d.time, value: d.vwap }))
          : []
      );
    }

    if (ema200SeriesRef.current) {
      ema200SeriesRef.current.setData(
        showEma200
          ? chartData
              .filter((d) => d.ema_200 != null && d.ema_200 > 0)
              .map((d) => ({ time: d.time, value: d.ema_200 }))
          : []
      );
    }

    candleSeriesRef.current.setMarkers(markers);

    if (showMacd && macdHistSeriesRef.current && macdLineSeriesRef.current && macdSignalSeriesRef.current) {
      macdHistSeriesRef.current.setData(
        macdData.map((m) => ({
          time: m.time,
          value: m.histogram,
          color: m.histogram >= 0 ? "rgba(16, 185, 129, 0.7)" : "rgba(244, 63, 94, 0.7)",
        }))
      );
      macdLineSeriesRef.current.setData(macdData.map((m) => ({ time: m.time, value: m.macd })));
      macdSignalSeriesRef.current.setData(macdData.map((m) => ({ time: m.time, value: m.signal })));
    }
  }, [chartData, macdData, showVwap, showEma200, showVolume, showMacd, markers]);

  // Draw / refresh daily CPR (TC, Pivot, BC) horizontal reference lines and auto-frame them
  useEffect(() => {
    const series = candleSeriesRef.current;
    if (!series) return;

    for (const oldLine of cprLinesRef.current) {
      try {
        series.removePriceLine(oldLine);
      } catch {
        // Ignore stale handle on unmount
      }
    }
    cprLinesRef.current = [];

    if (showCpr && cprLevels) {
      const specs = [
        { price: cprLevels.tc, color: "#A855F7", title: "CPR TC" },
        { price: cprLevels.pivot, color: "#818CF8", title: "PIVOT" },
        { price: cprLevels.bc, color: "#A855F7", title: "CPR BC" },
      ];
      for (const s of specs) {
        if (s.price > 0) {
          cprLinesRef.current.push(
            series.createPriceLine({
              price: s.price,
              color: s.color,
              lineWidth: 1,
              lineStyle: LineStyle.Dotted,
              axisLabelVisible: true,
              title: s.title,
            })
          );
        }
      }
    }

    // Force Y-axis autoscale recalculation so autoscaleInfoProvider frames CPR levels immediately
    if (!userManuallyZoomedRef.current) {
      chartRef.current?.priceScale("right").applyOptions({ autoScale: true });
    }
  }, [cprLevels, showCpr, symbol]);

  // Draw / refresh ENTRY, TARGET, and SL dashed price lines cleanly
  useEffect(() => {
    const series = candleSeriesRef.current;
    if (!series) return;

    for (const oldLine of priceLinesRef.current) {
      try {
        series.removePriceLine(oldLine);
      } catch {
        // Ignore stale handle on unmount
      }
    }
    priceLinesRef.current = [];

    if (!activeLevels) return;

    if (activeLevels.entry > 0) {
      priceLinesRef.current.push(
        series.createPriceLine({
          price: activeLevels.entry,
          color: "#38BDF8",
          lineWidth: 1,
          lineStyle: LineStyle.Dashed,
          axisLabelVisible: true,
          title: "ENTRY",
        })
      );
    }
    if (activeLevels.target > 0) {
      priceLinesRef.current.push(
        series.createPriceLine({
          price: activeLevels.target,
          color: "#10B981",
          lineWidth: 1,
          lineStyle: LineStyle.Dashed,
          axisLabelVisible: true,
          title: "TARGET",
        })
      );
    }
    if (activeLevels.sl > 0) {
      priceLinesRef.current.push(
        series.createPriceLine({
          price: activeLevels.sl,
          color: "#F43F5E",
          lineWidth: 1,
          lineStyle: LineStyle.Dashed,
          axisLabelVisible: true,
          title: "SL",
        })
      );
    }
  }, [activeLevels, symbol]);

  // Auto-fit chart viewport whenever selectedSymbol or timeframe changes
  useEffect(() => {
    userManuallyZoomedRef.current = false;
    if (chartRef.current && chartData.length > 0) {
      const timer = setTimeout(() => {
        autoFrameRecentCandles();
      }, 50);
      return () => clearTimeout(timer);
    }
  }, [symbol, timeframe, chartData.length, autoFrameRecentCandles]);

  // Live tick update on rightmost bar
  useEffect(() => {
    if (!tick || !candleSeriesRef.current || chartData.length === 0) return;
    const lastBar = chartData[chartData.length - 1];
    candleSeriesRef.current.update({
      time: lastBar.time,
      open: lastBar.open,
      high: Math.max(lastBar.high, tick.ltp),
      low: Math.min(lastBar.low, tick.ltp),
      close: tick.ltp,
    });

    if (!userManuallyZoomedRef.current && chartRef.current) {
      chartRef.current.timeScale().scrollToRealTime();
      macdChartRef.current?.timeScale().scrollToRealTime();
    }
  }, [tick, chartData]);

  return (
    <div className="h-full w-full flex flex-col bg-cockpit-card rounded-xl border border-cockpit-border overflow-hidden">
      {/* Chart Header Controls */}
      <div className="h-11 shrink-0 border-b border-cockpit-border px-4 flex items-center justify-between select-none">
        <div className="flex items-center space-x-3">
          <div className="flex items-baseline space-x-2">
            <span className="font-bold text-base text-white tracking-wide">{symbol}</span>
            <span className="text-xs font-mono text-cockpit-muted">
              {profile?.parent_index || "NSE"} • IST
            </span>
          </div>

          <div className="h-3.5 w-px bg-cockpit-border" />

          {/* Live Price from Tick */}
          <div className="flex items-baseline space-x-2">
            <span className="font-mono text-base font-bold text-white tabular-nums">
              ₹{tick?.ltp?.toFixed(2) || (chartData[chartData.length - 1]?.close || 0).toFixed(2)}
            </span>
            <span className="text-[11px] font-mono text-cockpit-muted">
              Vol: {tick?.volume?.toLocaleString() || "0"}
            </span>
          </div>
        </div>

        {/* Timeframe Switcher + Indicator Toggles */}
        <div className="flex items-center space-x-1.5 text-xs font-mono">
          {onTimeframeChange && (
            <div className="flex items-center bg-cockpit-surface border border-cockpit-border rounded p-0.5 mr-1">
              {TIMEFRAME_BUTTONS.map((tf) => (
                <button
                  key={tf.value}
                  type="button"
                  onClick={() => onTimeframeChange(tf.value)}
                  className={`px-2 py-0.5 rounded text-[11px] font-bold transition ${
                    timeframe === tf.value
                      ? "bg-cockpit-blue/20 text-cockpit-blue border border-cockpit-blue/40"
                      : "text-cockpit-muted hover:text-white border border-transparent"
                  }`}
                >
                  {tf.label}
                </button>
              ))}
            </div>
          )}

          <button
            type="button"
            onClick={() => setShowVwap(!showVwap)}
            className={`px-2 py-1 rounded border transition ${
              showVwap
                ? "bg-cyan-500/20 border-cyan-500/50 text-cyan-400 font-bold"
                : "bg-cockpit-surface border-cockpit-border text-cockpit-muted"
            }`}
          >
            VWAP
          </button>

          <button
            type="button"
            onClick={() => setShowEma200(!showEma200)}
            className={`px-2 py-1 rounded border transition ${
              showEma200
                ? "bg-amber-500/20 border-amber-500/50 text-amber-400 font-bold"
                : "bg-cockpit-surface border-cockpit-border text-cockpit-muted"
            }`}
          >
            EMA(200)
          </button>

          <button
            type="button"
            onClick={() => setShowCpr(!showCpr)}
            title="Toggle Daily CPR (TC, Pivot, BC)"
            className={`px-2 py-1 rounded border transition ${
              showCpr
                ? "bg-purple-500/20 border-purple-500/50 text-purple-300 font-bold"
                : "bg-cockpit-surface border-cockpit-border text-cockpit-muted"
            }`}
          >
            CPR
          </button>

          <button
            type="button"
            onClick={() => setShowMacd(!showMacd)}
            title="Toggle MACD (12, 26, 9) Sub-Pane"
            className={`px-2 py-1 rounded border transition ${
              showMacd
                ? "bg-blue-500/20 border-blue-500/50 text-blue-300 font-bold"
                : "bg-cockpit-surface border-cockpit-border text-cockpit-muted"
            }`}
          >
            MACD
          </button>

          <button
            type="button"
            onClick={() => setShowVolume(!showVolume)}
            className={`px-2 py-1 rounded border transition ${
              showVolume
                ? "bg-sky-500/20 border-sky-500/50 text-sky-400 font-bold"
                : "bg-cockpit-surface border-cockpit-border text-cockpit-muted"
            }`}
          >
            VOL
          </button>

          <div className="h-3.5 w-px bg-cockpit-border" />

          <button
            type="button"
            onClick={() => {
              userManuallyZoomedRef.current = false;
              autoFrameRecentCandles();
            }}
            title="Reset / Fit View (Auto-frame recent ~75 candles & center LTP)"
            className="px-2 py-1 rounded bg-cockpit-surface hover:bg-cockpit-hover border border-cockpit-border text-cockpit-muted hover:text-white transition flex items-center space-x-1"
          >
            <Maximize2 className="h-3.5 w-3.5 text-blue-400" />
            <span className="hidden sm:inline">Fit View</span>
          </button>
        </div>
      </div>

      {/* Main Price Chart + Synchronized MACD (12, 26, 9) Sub-Pane */}
      <div className="flex-1 min-h-0 flex flex-col">
        <div className="relative flex-1 w-full min-h-[160px]">
          <div ref={chartContainerRef} className="absolute inset-0" />
        </div>
        {showMacd && (
          <div className="relative h-[112px] shrink-0 border-t border-cockpit-border bg-[#090D16]">
            <div className="absolute top-1 left-3 z-10 text-[9px] font-mono text-slate-400 pointer-events-none flex items-center space-x-2">
              <span className="font-bold text-slate-300">MACD (12, 26, 9)</span>
              <span className="text-sky-400">● MACD</span>
              <span className="text-amber-400">● Signal</span>
            </div>
            <div ref={macdContainerRef} className="absolute inset-0" />
          </div>
        )}
      </div>
    </div>
  );
};
