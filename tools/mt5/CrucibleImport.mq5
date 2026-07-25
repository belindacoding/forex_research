//+------------------------------------------------------------------+
//| Crucible M2.5: custom symbol 创建 + Dukascopy tick 导入            |
//| 读 MQL5\Files\crucible_ticks.csv（ts_utc_ms,bid,ask），建           |
//| XAUUSD.CRU 并全量替换 tick。完成后 TerminalClose 退出。             |
//|                                                                  |
//| 契约（与 symbols/XAUUSD.yaml 对齐，tools/mt5/export_ticks.py 负责  |
//| 在导出时用引擎 Quantizer 预量化到 tick_size，MT5 侧不做二次舍入）：  |
//|   digits=2 / tick_size=0.01 / tick_value=1.0 / contract=100       |
//| 每次导入先删除旧 symbol 再重建——避免复用残留区间外旧 tick。         |
//| 全量写入校验：written 必须等于读入行数，部分写入=失败。             |
//+------------------------------------------------------------------+
#property strict
#property script_show_inputs false

const string SYM = "XAUUSD.CRU";

void Fail(const string why, const int code, const int rc)
  {
   PrintFormat("crucible-import-fail %s err=%d", why, code);
   TerminalClose(rc);
  }

void OnStart()
  {
   // —— 删旧重建：残留旧 tick 会污染数据集 ——
   bool is_custom = false;
   if(SymbolExist(SYM, is_custom))
     {
      SymbolSelect(SYM, false);
      if(!is_custom || !CustomSymbolDelete(SYM))
        { Fail("delete", GetLastError(), 4); return; }
     }
   if(!CustomSymbolCreate(SYM, "Crucible"))
     { Fail("create", GetLastError(), 1); return; }

   // 合约规格：与 symbols/XAUUSD.yaml 一致（M6 parity 用 FTMO spec 快照替换）
   CustomSymbolSetInteger(SYM, SYMBOL_DIGITS, 2);
   CustomSymbolSetDouble(SYM, SYMBOL_TRADE_TICK_SIZE, 0.01);
   CustomSymbolSetDouble(SYM, SYMBOL_TRADE_TICK_VALUE, 1.0);
   CustomSymbolSetDouble(SYM, SYMBOL_TRADE_CONTRACT_SIZE, 100);
   CustomSymbolSetDouble(SYM, SYMBOL_VOLUME_MIN, 0.01);
   CustomSymbolSetDouble(SYM, SYMBOL_VOLUME_STEP, 0.01);
   CustomSymbolSetDouble(SYM, SYMBOL_VOLUME_MAX, 100);
   SymbolSelect(SYM, true);

   int fh = FileOpen("crucible_ticks.csv", FILE_READ | FILE_CSV | FILE_ANSI, ',');
   if(fh == INVALID_HANDLE)
     { Fail("open", GetLastError(), 2); return; }

   MqlTick ticks[];
   int cap = 600000, n = 0;
   ArrayResize(ticks, cap);
   while(!FileIsEnding(fh))
     {
      string s_ms = FileReadString(fh);
      if(s_ms == "") break;
      long ms   = StringToInteger(s_ms);
      double bid = StringToDouble(FileReadString(fh));
      double ask = StringToDouble(FileReadString(fh));
      ticks[n].time      = (datetime)(ms / 1000);
      ticks[n].time_msc  = ms;
      ticks[n].bid       = bid;
      ticks[n].ask       = ask;
      ticks[n].last      = 0;
      ticks[n].volume    = 0;
      ticks[n].flags     = TICK_FLAG_BID | TICK_FLAG_ASK;
      n++;
      if(n >= cap) { cap += 200000; ArrayResize(ticks, cap); }
     }
   FileClose(fh);
   if(n == 0) { Fail("empty-csv", 0, 5); return; }
   ArrayResize(ticks, n);

   int written = CustomTicksReplace(SYM, ticks[0].time_msc, ticks[n-1].time_msc, ticks);
   if(written != n)   // 乱序等情况下 API 可能部分写入仍返回正数——必须全量
     { PrintFormat("crucible-import-fail replace written=%d n=%d err=%d",
                   written, n, GetLastError());
       TerminalClose(3); return; }

   PrintFormat("crucible-import-ok n=%d written=%d first=%s last=%s",
               n, written,
               TimeToString(ticks[0].time, TIME_DATE|TIME_SECONDS),
               TimeToString(ticks[n-1].time, TIME_DATE|TIME_SECONDS));
   TerminalClose(0);
  }
