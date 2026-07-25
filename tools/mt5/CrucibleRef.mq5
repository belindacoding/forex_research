//+------------------------------------------------------------------+
//| Crucible M2.5 参考 EA：每天固定时刻开多，持有 HoldMinutes 后平仓。  |
//|                                                                  |
//| 用途是环境确定性裁决（同 ex5 + 同数据连跑 ≥5 次，输出逐字节一致），  |
//| 不是策略。开仓时刻以 UTC 声明（OpenHourUTC/OpenMinUTC），由 runner  |
//| 按 engine.clock 把"伦敦 15:00"映射到测试窗口的 UTC——DST 换算不进   |
//| MQL5（tick 数据是 Dukascopy UTC；server tz 映射属 M6 parity 范畴）。|
//|                                                                  |
//| 结构化输出（FILE_COMMON，整数量化域 §7.3.9）：                      |
//|   crucible_decisions.csv: ts_ms,seq,action,price_ticks,vol_steps  |
//|   crucible_trades.csv:    ts_ms,action,fill_ticks,vol_steps,ret   |
//| 不写任何墙钟时间/随机值——字节一致性要求输出全部来自 tester 时间轴。 |
//+------------------------------------------------------------------+
#property strict

input int    OpenHourUTC = 14;    // 2025-06 窗口：伦敦 15:00 BST = 14:00 UTC
input int    OpenMinUTC  = 0;
input int    HoldMinutes = 60;
input double Lots        = 0.10;

int      g_dec = INVALID_HANDLE, g_trd = INVALID_HANDLE;
int      g_seq = 0;
ulong    g_pos_ticket = 0;
datetime g_open_time = 0;
int      g_last_open_day = -1;
double   g_ts;                    // tick size 缓存

long PriceTicks(const double price) { return (long)MathRound(price / g_ts); }

void Dec(const long ms, const string action, const long ticks, const long steps)
  {
   FileWriteString(g_dec, IntegerToString(ms) + "," + IntegerToString(g_seq) + ","
                   + action + "," + IntegerToString(ticks) + ","
                   + IntegerToString(steps) + "\n");
   g_seq++;
  }

void Trd(const long ms, const string action, const long ticks, const long steps,
         const uint ret)
  {
   FileWriteString(g_trd, IntegerToString(ms) + "," + action + ","
                   + IntegerToString(ticks) + "," + IntegerToString(steps) + ","
                   + IntegerToString(ret) + "\n");
  }

int OnInit()
  {
   g_ts = SymbolInfoDouble(_Symbol, SYMBOL_TRADE_TICK_SIZE);
   g_dec = FileOpen("crucible_decisions.csv", FILE_WRITE | FILE_TXT | FILE_ANSI | FILE_COMMON);
   g_trd = FileOpen("crucible_trades.csv",    FILE_WRITE | FILE_TXT | FILE_ANSI | FILE_COMMON);
   if(g_dec == INVALID_HANDLE || g_trd == INVALID_HANDLE)
     { PrintFormat("crucible-ref-fail open err=%d", GetLastError()); return INIT_FAILED; }
   Print("crucible-ref-init common=", TerminalInfoString(TERMINAL_COMMONDATA_PATH));
   return INIT_SUCCEEDED;
  }

void OnDeinit(const int reason)
  {
   if(g_dec != INVALID_HANDLE) FileClose(g_dec);
   if(g_trd != INVALID_HANDLE) FileClose(g_trd);
  }

bool SendDeal(const ENUM_ORDER_TYPE type, const double price, const ulong position,
              MqlTradeResult &result)
  {
   MqlTradeRequest req;
   ZeroMemory(req); ZeroMemory(result);
   req.action    = TRADE_ACTION_DEAL;
   req.symbol    = _Symbol;
   req.volume    = Lots;
   req.type      = type;
   req.price     = price;
   req.deviation = 10;
   req.position  = position;
   req.type_filling = ORDER_FILLING_IOC;
   return OrderSend(req, result);
  }

void OnTick()
  {
   MqlTick tk;
   if(!SymbolInfoTick(_Symbol, tk)) return;
   MqlDateTime dt;
   TimeToStruct(tk.time, dt);

   // —— 平仓：持有到点，从生效 tick 起市价平（§7.3.1 语义在 EA 侧同构）——
   if(g_pos_ticket != 0 && tk.time - g_open_time >= HoldMinutes * 60)
     {
      Dec(tk.time_msc, "close", PriceTicks(tk.bid), (long)MathRound(Lots / 0.01));
      MqlTradeResult r;
      if(SendDeal(ORDER_TYPE_SELL, tk.bid, g_pos_ticket, r))
         Trd(tk.time_msc, "close", PriceTicks(r.price),
             (long)MathRound(r.volume / 0.01), r.retcode);
      else
         Trd(tk.time_msc, "close_fail", 0, 0, r.retcode);
      g_pos_ticket = 0;
      return;
     }

   // —— 开仓：每天一次，到达声明的 UTC 时刻后的第一个 tick ——
   if(g_pos_ticket == 0 && dt.day != g_last_open_day
      && (dt.hour > OpenHourUTC || (dt.hour == OpenHourUTC && dt.min >= OpenMinUTC))
      && dt.hour < 22)                       // 只在当日时段内补开，避免跨日误触发
     {
      g_last_open_day = dt.day;
      Dec(tk.time_msc, "open", PriceTicks(tk.ask), (long)MathRound(Lots / 0.01));
      MqlTradeResult r;
      if(SendDeal(ORDER_TYPE_BUY, tk.ask, 0, r))
        {
         Trd(tk.time_msc, "open", PriceTicks(r.price),
             (long)MathRound(r.volume / 0.01), r.retcode);
         g_open_time = tk.time;
         if(PositionsTotal() > 0)
            g_pos_ticket = PositionGetTicket(PositionsTotal() - 1);
        }
      else
         Trd(tk.time_msc, "open_fail", 0, 0, r.retcode);
     }
  }
