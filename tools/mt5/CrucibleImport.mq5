//+------------------------------------------------------------------+
//| Crucible M2.5: custom symbol 创建 + Dukascopy tick 导入            |
//| 读 MQL5\Files\crucible_ticks.csv（ts_utc_ms,bid,ask），建           |
//| XAUUSD.CRU 并 CustomTicksReplace。完成后 TerminalClose 退出，       |
//| 使全流程可 headless 自动化。                                        |
//+------------------------------------------------------------------+
#property strict
#property script_show_inputs false

const string SYM = "XAUUSD.CRU";

void OnStart()
  {
   int rc = 0;
   if(!CustomSymbolCreate(SYM, "Crucible"))
     {
      if(GetLastError() != 5304)          // 5304 = 已存在，可继续
        { PrintFormat("crucible-import-fail create err=%d", GetLastError());
          TerminalClose(1); return; }
     }
   CustomSymbolSetInteger(SYM, SYMBOL_DIGITS, 3);
   CustomSymbolSetDouble(SYM, SYMBOL_TRADE_TICK_SIZE, 0.001);
   CustomSymbolSetDouble(SYM, SYMBOL_TRADE_TICK_VALUE, 0.1);
   CustomSymbolSetDouble(SYM, SYMBOL_TRADE_CONTRACT_SIZE, 100);
   CustomSymbolSetDouble(SYM, SYMBOL_VOLUME_MIN, 0.01);
   CustomSymbolSetDouble(SYM, SYMBOL_VOLUME_STEP, 0.01);
   CustomSymbolSetDouble(SYM, SYMBOL_VOLUME_MAX, 100);
   SymbolSelect(SYM, true);

   int fh = FileOpen("crucible_ticks.csv", FILE_READ | FILE_CSV | FILE_ANSI, ',');
   if(fh == INVALID_HANDLE)
     { PrintFormat("crucible-import-fail open err=%d", GetLastError());
       TerminalClose(2); return; }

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
   ArrayResize(ticks, n);

   int written = CustomTicksReplace(SYM, ticks[0].time_msc, ticks[n-1].time_msc, ticks);
   if(written <= 0)
     { PrintFormat("crucible-import-fail replace err=%d", GetLastError()); rc = 3; }
   else
      PrintFormat("crucible-import-ok n=%d written=%d first=%s last=%s",
                  n, written,
                  TimeToString(ticks[0].time, TIME_DATE|TIME_SECONDS),
                  TimeToString(ticks[n-1].time, TIME_DATE|TIME_SECONDS));
   TerminalClose(rc);
  }
