// Compiles and runs a snippet of Enforce Script inside Workbench, for the wb_evaluate_script MCP tool.
// Workbench's built-in EvaluateScript NET API call is in the docs but missing from current builds,
// so this handler compiles the text itself against the WorkbenchGame script module.
// The snippet must define an argument-less Main(). A wrapper converts its return value to text, so Call()
// always writes into a string whatever Main() returns (a void Main() comes back as "unknown").
// Error lines from CompileScript count from 0.
// Install: copy to <your mod>/Scripts/WorkbenchGame/RadioCheck/, then reload scripts.

class RadioCheck_EvalRequest : JsonApiStruct
{
	string script;

	void RadioCheck_EvalRequest()
	{
		RegV("script");
	}
}

class RadioCheck_EvalResponse : JsonApiStruct
{
	bool compiled;
	bool called;
	string result;
	string error;
	int errorLine;

	void RadioCheck_EvalResponse()
	{
		RegV("compiled");
		RegV("called");
		RegV("result");
		RegV("error");
		RegV("errorLine");
	}
}

class RadioCheck_Eval : NetApiHandler
{
	override JsonApiStruct GetRequest()
	{
		return new RadioCheck_EvalRequest();
	}

	override JsonApiStruct GetResponse(JsonApiStruct request)
	{
		RadioCheck_EvalRequest req = RadioCheck_EvalRequest.Cast(request);
		RadioCheck_EvalResponse response = new RadioCheck_EvalResponse();

		string source = req.script + "\nstring RadioCheck_EvalEntry() { return string.ToString(Main(), false, false, false); }\n";
		string errorText;
		int errorLine;
		ScriptModule module = ScriptModule.CompileScript(Workbench.GetWBGameScriptModule(), source, errorText, errorLine);
		if (!module)
		{
			response.error = errorText;
			response.errorLine = errorLine;
			return response;
		}
		response.compiled = true;

		string result;
		response.called = module.Call(null, "RadioCheck_EvalEntry", false, result);
		response.result = result;
		if (!response.called)
			response.error = "Main() was compiled but couldn't be called.";
		return response;
	}
}
