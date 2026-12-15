import java.io.BufferedReader;
import java.io.BufferedWriter;
import java.io.File;
import java.io.InputStreamReader;
import java.io.OutputStreamWriter;
import java.io.PrintWriter;
import java.nio.charset.StandardCharsets;
import java.util.List;
import org.json.JSONException;
import org.json.JSONObject;

/**
 * KUMA evaluation entry point for Fridgemate: {@code java -jar my-agent.jar --eval-session}.
 *
 * <p>Fridgemate's agent is written in Python, so this class is a thin transport bridge. It starts ONE
 * Python evaluation session ({@code python -m server.eval_session}) per KUMA Case and forwards each JSON
 * line unchanged. The Python process keeps the agent, its conversation memory and the household data for
 * the whole Case, so later Inputs see the effects of earlier ones.
 *
 * <p>Protocol (per Input): stdin {"id","input","otlp"} -> stdout {"id","output","telemetry_export_ok"}.
 * stdout carries JSON only; diagnostics go to stderr. An execution failure exits nonzero.
 */
public final class EvalMain {
    static final String DEFAULT_PYTHON = "/opt/fridgemate-venv/bin/python";
    static final String DEFAULT_HOME = "/opt/fridgemate";

    public static void main(String[] args) {
        if (args.length != 1 || !args[0].equals("--eval-session")) {
            System.err.println("Usage: java -jar my-agent.jar --eval-session");
            System.exit(2);
        }
        String python = envOr("FRIDGEMATE_PYTHON", DEFAULT_PYTHON);
        String home = envOr("FRIDGEMATE_HOME", DEFAULT_HOME);
        System.exit(run(List.of(python, "-m", "server.eval_session"), new File(home)));
    }

    static String envOr(String name, String fallback) {
        String value = System.getenv(name);
        return value == null || value.isBlank() ? fallback : value;
    }

    /** Runs one Case: starts the agent session once, then relays every Input until EOF. */
    static int run(List<String> command, File workingDir) {
        Process agent;
        try {
            agent = new ProcessBuilder(command).directory(workingDir)
                .redirectError(ProcessBuilder.Redirect.INHERIT).start();
        } catch (Exception error) {
            System.err.println("Could not start the Fridgemate agent session: " + error.getMessage());
            return 1;
        }
        try (BufferedReader in = new BufferedReader(new InputStreamReader(System.in, StandardCharsets.UTF_8));
             BufferedWriter toAgent = new BufferedWriter(
                 new OutputStreamWriter(agent.getOutputStream(), StandardCharsets.UTF_8));
             BufferedReader fromAgent = new BufferedReader(
                 new InputStreamReader(agent.getInputStream(), StandardCharsets.UTF_8))) {
            PrintWriter out = new PrintWriter(System.out, true, StandardCharsets.UTF_8);
            String line;
            while ((line = in.readLine()) != null) {
                if (line.isBlank()) {
                    continue;
                }
                String id = new JSONObject(line).getString("id");
                toAgent.write(line);
                toAgent.newLine();
                toAgent.flush();
                String reply = fromAgent.readLine();
                if (reply == null) {
                    throw new IllegalStateException("the agent session ended before answering Input " + id);
                }
                JSONObject response = new JSONObject(reply);
                if (!id.equals(response.optString("id")) || !response.has("output")) {
                    throw new IllegalStateException("the agent returned a mismatched response for Input " + id);
                }
                out.println(response.toString());
                if (out.checkError()) {
                    throw new IllegalStateException("Response pipe closed");
                }
            }
            toAgent.close();  // EOF tells the Python session to finish
            return agent.waitFor() == 0 ? 0 : 1;
        } catch (JSONException | IllegalStateException error) {
            System.err.println("Evaluation failed: " + error.getMessage());
        } catch (Exception error) {
            System.err.println("Evaluation failed: " + error);
        } finally {
            agent.destroy();
        }
        return 1;
    }
}
