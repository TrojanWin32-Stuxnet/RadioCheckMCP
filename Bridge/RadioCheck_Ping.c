// Smallest possible custom NET API endpoint, used by the wb_radio_check MCP tool.
// The handler's class name is the API function name: clients call it with APIFunc = "RadioCheck_Ping".
// Install: copy to <your mod>/Scripts/WorkbenchGame/RadioCheck/, then reload scripts
// (wb_reload_scripts, or the built-in ReloadScripts NET API call). No restart needed.

class RadioCheck_PingRequest : JsonApiStruct
{
	string message;

	void RadioCheck_PingRequest()
	{
		RegV("message");
	}
}

class RadioCheck_PingResponse : JsonApiStruct
{
	string reply;

	void RadioCheck_PingResponse()
	{
		RegV("reply");
	}
}

class RadioCheck_Ping : NetApiHandler
{
	override JsonApiStruct GetRequest()
	{
		return new RadioCheck_PingRequest();
	}

	override JsonApiStruct GetResponse(JsonApiStruct request)
	{
		RadioCheck_PingRequest req = RadioCheck_PingRequest.Cast(request);

		Print("[RadioCheck] " + req.message);

		RadioCheck_PingResponse response = new RadioCheck_PingResponse();
		response.reply = "Loud and clear: " + req.message;
		return response;
	}
}
