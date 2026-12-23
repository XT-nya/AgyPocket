using System.Diagnostics;
using System.Net;
using System.Net.Sockets;
using System.Net.WebSockets;
using System.Runtime.InteropServices;

internal static class LocalSocket
{
    [DllImport("iphlpapi.dll")]
    static extern uint GetExtendedTcpTable(IntPtr table, ref int size, bool order, int family, int kind, int reserved);

    // MIB_TCPTABLE_OWNER_PID, IPv4. Check the peer endpoint before HTTP upgrade
    // so another process winning the ephemeral port cannot receive the token.
    static bool OwnedBy(int port, int peer, int pid)
    {
        int size = 0;
        GetExtendedTcpTable(IntPtr.Zero, ref size, false, 2, 5, 0);
        if (size <= 0) return false;
        var table = Marshal.AllocHGlobal(size);
        try
        {
            if (GetExtendedTcpTable(table, ref size, false, 2, 5, 0) != 0) return false;
            int count = Marshal.ReadInt32(table);
            for (int i = 0; i < count; i++)
            {
                IntPtr row = table + 4 + i * 24;
                int Port(int offset) => (ushort)IPAddress.NetworkToHostOrder(Marshal.ReadInt16(row, offset));
                if (Marshal.ReadInt32(row) == 5 && Marshal.ReadInt32(row, 20) == pid &&
                    Marshal.ReadInt32(row, 4) == 0x0100007f && Marshal.ReadInt32(row, 12) == 0x0100007f &&
                    Port(8) == port && Port(16) == peer) return true;
            }
            return false;
        }
        finally { Marshal.FreeHGlobal(table); }
    }

    public static async Task<ClientWebSocket> Connect(Process child, int port, string token)
    {
        using var timeout = new CancellationTokenSource(TimeSpan.FromSeconds(15));
        var ct = timeout.Token;
        using var handler = new SocketsHttpHandler {
            UseProxy = false, AllowAutoRedirect = false,
            ConnectCallback = async (_, cancellation) => {
                while (!child.HasExited)
                {
                    var socket = new Socket(AddressFamily.InterNetwork, SocketType.Stream, ProtocolType.Tcp);
                    try
                    {
                        await socket.ConnectAsync(IPAddress.Loopback, port, cancellation);
                        if (!OwnedBy(port, ((IPEndPoint)socket.LocalEndPoint!).Port, child.Id) || child.HasExited)
                            throw new IOException();
                        return new NetworkStream(socket, true);
                    }
                    catch (SocketException ex) when (ex.SocketErrorCode == SocketError.ConnectionRefused)
                    { socket.Dispose(); await Task.Delay(60, cancellation); }
                    catch { socket.Dispose(); throw; }
                }
                throw new IOException();
            }
        };
        using var http = new HttpMessageInvoker(handler, false);
        var ws = new ClientWebSocket();
        ws.Options.SetRequestHeader("Authorization", "Bearer " + token);
        try { await ws.ConnectAsync(new Uri($"ws://127.0.0.1:{port}"), http, ct); return ws; }
        catch { ws.Dispose(); throw; }
    }
}
