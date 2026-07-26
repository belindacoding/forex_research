//+------------------------------------------------------------------+
//| Crucible: 导出当前账户的 XAUUSD symbol specification               |
//| 用途：填写 symbols/XAUUSD.yaml 的待核实字段（max_lot、stops_level、 |
//| freeze_level、filling_modes、swap.*）。规格以 FTMO 账户的 MT5      |
//| specification 为准，不得凭记忆/官网表格填写——本脚本就是那个        |
//| "从账户读"的通道。                                                 |
//|                                                                  |
//| 前置：在 MT5 GUI 登录 FTMO 账户一次（symbols.dat 刷新为 FTMO 规格）。|
//| 运行：ini [StartUp] Script=Crucible\DumpSpec → headless 跑完自退。 |
//| 输出：MQL5\Files\crucible_spec.txt（key=value 行 + 账户上下文）。   |
//+------------------------------------------------------------------+
#property strict
#property script_show_inputs false

const string SYM = "XAUUSD";

void W(const int fh, const string k, const string v)
  { FileWriteString(fh, k + "=" + v + "\n"); }

void OnStart()
  {
   // 等待终端连上 trade server（最多 90s）——离线缓存的 tick_value 等
   // 派生字段会是 0/陈旧值；连不上也继续 dump，但 connected 字段会说明
   int waited = 0;
   while(!TerminalInfoInteger(TERMINAL_CONNECTED) && waited < 90)
     { Sleep(1000); waited++; }

   if(!SymbolSelect(SYM, true))
     { PrintFormat("crucible-spec-fail select err=%d", GetLastError());
       TerminalClose(1); return; }
   Sleep(3000);   // 给 symbol 规格同步留时间

   int fh = FileOpen("crucible_spec.txt", FILE_WRITE | FILE_TXT | FILE_ANSI);
   if(fh == INVALID_HANDLE)
     { PrintFormat("crucible-spec-fail open err=%d", GetLastError());
       TerminalClose(2); return; }

   // —— 账户上下文（判断这份规格来自哪个 server/账户）——
   W(fh, "connected", IntegerToString((int)TerminalInfoInteger(TERMINAL_CONNECTED)));
   W(fh, "account_server", AccountInfoString(ACCOUNT_SERVER));
   W(fh, "account_login", IntegerToString((int)AccountInfoInteger(ACCOUNT_LOGIN)));
   W(fh, "account_company", AccountInfoString(ACCOUNT_COMPANY));
   W(fh, "account_leverage", IntegerToString((int)AccountInfoInteger(ACCOUNT_LEVERAGE)));
   W(fh, "account_margin_mode", IntegerToString((int)AccountInfoInteger(ACCOUNT_MARGIN_MODE)));
   W(fh, "terminal_build", IntegerToString(TerminalInfoInteger(TERMINAL_BUILD)));
   W(fh, "dump_time_server", TimeToString(TimeCurrent(), TIME_DATE|TIME_SECONDS));

   // —— 待核实字段（symbols/XAUUSD.yaml 的 null 项）——
   W(fh, "max_lot", DoubleToString(SymbolInfoDouble(SYM, SYMBOL_VOLUME_MAX), 2));
   W(fh, "stops_level_points", IntegerToString((int)SymbolInfoInteger(SYM, SYMBOL_TRADE_STOPS_LEVEL)));
   W(fh, "freeze_level_points", IntegerToString((int)SymbolInfoInteger(SYM, SYMBOL_TRADE_FREEZE_LEVEL)));
   W(fh, "filling_mode_flags", IntegerToString((int)SymbolInfoInteger(SYM, SYMBOL_FILLING_MODE)));
   W(fh, "swap_mode", IntegerToString((int)SymbolInfoInteger(SYM, SYMBOL_SWAP_MODE)));
   W(fh, "swap_long", DoubleToString(SymbolInfoDouble(SYM, SYMBOL_SWAP_LONG), 4));
   W(fh, "swap_short", DoubleToString(SymbolInfoDouble(SYM, SYMBOL_SWAP_SHORT), 4));
   W(fh, "swap_rollover_3days", IntegerToString((int)SymbolInfoInteger(SYM, SYMBOL_SWAP_ROLLOVER3DAYS)));

   // —— 交叉核对项（yaml 已填值的复核）——
   W(fh, "digits", IntegerToString((int)SymbolInfoInteger(SYM, SYMBOL_DIGITS)));
   W(fh, "tick_size", DoubleToString(SymbolInfoDouble(SYM, SYMBOL_TRADE_TICK_SIZE), 5));
   W(fh, "tick_value", DoubleToString(SymbolInfoDouble(SYM, SYMBOL_TRADE_TICK_VALUE), 5));
   W(fh, "contract_size", DoubleToString(SymbolInfoDouble(SYM, SYMBOL_TRADE_CONTRACT_SIZE), 2));
   W(fh, "min_lot", DoubleToString(SymbolInfoDouble(SYM, SYMBOL_VOLUME_MIN), 2));
   W(fh, "lot_step", DoubleToString(SymbolInfoDouble(SYM, SYMBOL_VOLUME_STEP), 2));

   FileClose(fh);
   Print("crucible-spec-ok");
   TerminalClose(0);
  }
