using Microsoft.AspNetCore.Components;
using Microsoft.AspNetCore.Components.Web;
using Microsoft.AspNetCore.Components.WebAssembly.Hosting;
using Microsoft.AspNetCore.Components.WebAssembly.Http;
using Microsoft.Extensions.Logging;
using Qc.App;
using Qc.App.Services;
using Qc.Data;
using Qc.Data.Cache;
using Qc.Data.Results;

var builder = WebAssemblyHostBuilder.CreateDefault(args);
builder.RootComponents.Add<App>("#app");
builder.RootComponents.Add<HeadOutlet>("head::after");

// the app's own files
builder.Services.AddSingleton(new HttpClient { BaseAddress = new Uri(builder.HostEnvironment.BaseAddress) });
builder.Services.AddSingleton<PipelineSources>();

// The QC data: ?root= in the address, else DataRoot in appsettings.json. Data clients request absolute
// addresses under that root, never relative to the app's base address.
builder.Services.AddSingleton(sp => DataRootOptions.Resolve(
    sp.GetRequiredService<NavigationManager>().Uri,
    builder.HostEnvironment.BaseAddress,
    builder.Configuration["DataRoot"]));
var dataHttp = new HttpClient();
builder.Services.AddSingleton<DuckDbEngine>();
builder.Services.AddSingleton<AppState>();
builder.Services.AddSingleton<IQueryEngine>(sp => sp.GetRequiredService<DuckDbEngine>());
builder.Services.AddSingleton(sp => new CacheClient(
    dataHttp,
    sp.GetRequiredService<IQueryEngine>(),
    sp.GetRequiredService<DataRootOptions>().Root,
    sp.GetRequiredService<ILogger<CacheClient>>(),
    // the manifest is rewritten in place: revalidate it every time instead of trusting the browser's cache
    request => request.SetBrowserRequestCache(BrowserRequestCache.NoCache)));
builder.Services.AddSingleton(sp => new InsightsClient(sp.GetRequiredService<CacheClient>()));
builder.Services.AddSingleton(sp => new ResultsClient(
    dataHttp,
    sp.GetRequiredService<DataRootOptions>().Root,
    sp.GetRequiredService<ILogger<ResultsClient>>()));

// the chat: the user's own Anthropic key, Python in Monty
builder.Services.AddSingleton<MontySandbox>();
builder.Services.AddSingleton<AgentService>();

var host = builder.Build();
// read ?root= from the address the app was opened with, before any navigation can drop it
host.Services.GetRequiredService<DataRootOptions>();
await host.RunAsync();
